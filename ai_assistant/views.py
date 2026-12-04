import json
import logging
import os

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from openai import OpenAI, OpenAIError

from ai_assistant.approval import confirm
from ai_assistant.instructions import INSTRUCTIONS
from ai_assistant.models import Conversation, Message, PendingAction, ToolExecution
from ai_assistant.tools import OPERATIONS, TOOLS
from MainApp.models import Match, ParticipationRequest
from MainApp.services.access import can_create, managed_competitions, require_manager
from MainApp.services.registration import entrants
from MainApp.services.scheduling import feasibility

logger = logging.getLogger(__name__)


def execute(conversation, call):
    try:
        function = OPERATIONS[call.name][0]
        result = {"ok": True, **function(conversation.actor, **json.loads(call.arguments))}
    except ValidationError as error:
        result = {"ok": False, "error": "; ".join(error.messages)}
    except (PermissionDenied, ObjectDoesNotExist, IntegrityError, ValueError, TypeError, KeyError):
        result = {"ok": False, "error": "The requested record or operation is unavailable."}
    result = json.dumps(result, cls=DjangoJSONEncoder)
    payload = json.loads(result)
    ToolExecution.objects.create(conversation=conversation, name=call.name[:80], succeeded=payload["ok"], result=payload)
    return {"type": "function_call_output", "call_id": call.call_id, "output": result}


def answer(conversation):
    client = OpenAI(timeout=20, max_retries=1)
    inputs = [{"role": entry.role, "content": entry.text} for entry in reversed(list(conversation.messages.order_by("-pk")[:16]))]
    for _ in range(8):
        response = client.responses.create(model=settings.OPENAI_MODEL, instructions=INSTRUCTIONS, input=inputs,
                                           tools=TOOLS, parallel_tool_calls=False, store=False, max_output_tokens=1200)
        calls = [item for item in response.output if item.type == "function_call"]
        if not calls:
            return response.output_text or "No answer was returned."
        inputs.extend(response.output)
        inputs.extend(execute(conversation, call) for call in calls[:1])
    return "The tool limit was reached. Review the recorded actions below before continuing."


@login_required
def chat(request):
    if not can_create(request.user) and not managed_competitions(request.user).exists():
        raise PermissionDenied
    conversation, _ = Conversation.objects.get_or_create(actor=request.user)
    configured = bool(os.getenv("OPENAI_API_KEY"))
    if request.method == "POST" and configured:
        text = request.POST.get("message", "").strip()
        recent = conversation.messages.filter(role="user", created_at__gt=timezone.now() - timezone.timedelta(minutes=1)).count()
        if not 1 <= len(text) <= 2500:
            messages.error(request, "Enter a message between 1 and 2,500 characters.")
        elif recent >= 5:
            messages.error(request, "The assistant has reached its per-minute limit.")
        else:
            Message.objects.create(conversation=conversation, role="user", text=text)
            try:
                result = answer(conversation)
            except OpenAIError:
                logger.warning("OpenAI request failed for conversation %s", conversation.pk)
                result = "The assistant service is temporarily unavailable. Review recorded actions below before retrying."
            Message.objects.create(conversation=conversation, role="assistant", text=result)
        return redirect("ai_chat")
    return render(request, "assistant.html", {"history": list(reversed(list(conversation.messages.order_by("-pk")[:30]))),
                  "executions": ToolExecution.objects.filter(conversation=conversation, succeeded=True).order_by("-pk")[:12],
                  "configured": configured, "pending": PendingAction.objects.filter(actor=request.user, state="pending",
                      expires_at__gt=timezone.now()).order_by("-pk")})


@login_required
def approval(request, pk):
    item = get_object_or_404(PendingAction, pk=pk, actor=request.user)
    require_manager(request.user, item.competition)
    if request.method == "POST":
        if request.POST.get("action") not in {"confirm", "cancel"}:
            return redirect("ai_approval", pk=pk)
        try:
            confirm(item, request.user, request.POST["action"] == "confirm")
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(request, "Approval recorded.")
            return redirect("manage_competition", pk=item.competition_id)
    match = Match.objects.filter(pk=item.payload.get("match"), schedule__division__competition=item.competition).first()
    participation = ParticipationRequest.objects.filter(pk=item.payload.get("request"), registration__competition=item.competition).first()
    publication = item.action in {"open", "closed", "publish_schedule"}
    review_rows = []
    if publication:
        for division in item.competition.divisions.all():
            actual = len(entrants(division))
            hypothetical = division.competition.entrant_capacity(division.kind)
            count = actual or hypothetical
            review_rows.append({"division": division, "count": count, "actual": actual,
                                "windows": feasibility(division, count)})
    return render(request, "approval.html", {"item": item, "event": item.competition, "match": match,
                                             "participation": participation, "publication": publication, "review_rows": review_rows})
