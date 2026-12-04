import logging

import stripe
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from MainApp.models import Registration
from MainApp.services.access import managed_competitions
from payments.models import Payment
from payments.services import checkout, receive, refund_payment

logger = logging.getLogger(__name__)


@login_required
@require_POST
def start(request, pk):
    registration = get_object_or_404(Registration, pk=pk, player=request.user)
    try:
        url = checkout(registration, request.user, request.build_absolute_uri(reverse("payment_success")),
                       request.build_absolute_uri(reverse("payment_cancel")),
                       acknowledged=request.POST.get("acknowledge") == "yes")
    except (ValidationError, stripe.StripeError) as error:
        messages.error(request, error.messages[0] if isinstance(error, ValidationError) else "Stripe Checkout is temporarily unavailable.")
        return redirect("dashboard")
    return redirect(url)


@csrf_exempt
@require_POST
def webhook(request):
    if not settings.STRIPE_WEBHOOK_SECRET:
        return HttpResponse(status=503)
    try:
        event = stripe.Webhook.construct_event(request.body, request.headers.get("Stripe-Signature", ""), settings.STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponse(status=400)
    try:
        receive(event.to_dict())
    except ValidationError:
        logger.warning("Rejected Stripe event %s", event.id)
        return HttpResponse(status=409)
    except stripe.StripeError:
        logger.warning("Stripe verification is temporarily unavailable for event %s", event.id)
        return HttpResponse(status=503)
    return HttpResponse(status=200)


@login_required
def history(request):
    return render(request, "payments.html", {"title": "Your payments", "payments": Payment.objects.filter(registration__player=request.user)})


@login_required
def payment_return(request, canceled=False):
    return render(request, "status.html", {"title": "Checkout canceled" if canceled else "Checkout returned",
        "description": "You can resume payment from your dashboard." if canceled else "Your registration will show as paid after Stripe confirms it."})


@permission_required("payments.view_payment", raise_exception=True)
def director_payments(request):
    payments = Payment.objects.filter(registration__competition__in=managed_competitions(request.user)
                                     ).select_related("registration__competition", "registration__player", "registration__division", "registration__team").prefetch_related("refunds")
    if request.GET.get("competition", "").isdigit():
        payments = payments.filter(registration__competition_id=request.GET["competition"])
    if request.GET.get("state"):
        payments = payments.filter(state=request.GET["state"])
    if request.GET.get("player"):
        payments = payments.filter(registration__player__username__icontains=request.GET["player"][:150])
    if request.GET.get("team"):
        payments = payments.filter(registration__team__name__icontains=request.GET["team"][:140])
    if request.GET.get("division", "").isascii() and request.GET.get("division", "").isdigit():
        payments = payments.filter(registration__division_id=request.GET["division"])
    if request.GET.get("export") == "csv":
        from MainApp.exports import csv_download

        rows = ((str(item.registration.competition), str(item.registration.division), str(item.registration),
                 str(item.registration.team or ""), item.state, item.amount, item.currency, item.refunded_amount)
                for item in payments)
        return csv_download("registration-payments.csv", ["Competition", "Division", "Player", "Team",
                            "Status", "Amount", "Currency", "Refunded"], rows)
    collected = {"paid", "payment_review", "partial_refund", "refund_pending", "refunded"}
    gross = sum(item.amount for item in payments if item.state in collected)
    refunded = sum(item.refunded_amount for item in payments)
    return render(request, "payments.html", {"title": "Competition payments", "payments": payments, "director": True,
                  "competitions": managed_competitions(request.user).prefetch_related("divisions"),
                  "gross": gross, "refunded": refunded, "net": gross - refunded,
                  "successful": sum(item.state in collected for item in payments),
                  "pending": sum(item.state == "pending" for item in payments),
                  "failed": sum(item.state == "failed" for item in payments)})


@permission_required("payments.add_refund", raise_exception=True)
@require_POST
def refund(request, pk):
    payment = get_object_or_404(Payment, pk=pk, registration__competition__in=managed_competitions(request.user))
    try:
        if request.POST.get("confirm") != "yes":
            raise ValidationError("Confirm the exceptional refund.")
        amount = forms.DecimalField(required=False, min_value=0.01, max_digits=8, decimal_places=2).clean(request.POST.get("amount"))
        refund_payment(payment, request.user, request.POST.get("reason", "")[:500], int(amount * 100) if amount is not None else None)
        messages.success(request, "Stripe accepted the exceptional refund request.")
    except (ValidationError, stripe.StripeError) as error:
        messages.error(request, error.messages[0] if isinstance(error, ValidationError) else "Stripe could not complete the refund.")
    return redirect("director_payments")
