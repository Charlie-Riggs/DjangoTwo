from datetime import UTC, datetime

import stripe
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from MainApp.models import AuditLog, Competition, Notification, Registration
from MainApp.services.registration import verify_capacity
from payments.models import Payment, Refund, WebhookEvent


def client():
    if not settings.STRIPE_SECRET_KEY:
        raise ValidationError("Stripe Checkout is unavailable until an administrator configures the integration.")
    if not settings.STRIPE_SECRET_KEY.startswith(("sk_test_", "rk_test_")) and (settings.DEBUG or not settings.STRIPE_ALLOW_LIVE):
        raise ValidationError("Stripe test credentials are required unless production live payments are explicitly enabled.")
    return stripe.StripeClient(settings.STRIPE_SECRET_KEY)


@transaction.atomic
def prepare_checkout(registration, actor, acknowledged):
    if registration.player_id != actor.pk:
        raise PermissionDenied
    competition = Competition.objects.select_for_update().get(pk=registration.competition_id)
    registration = Registration.objects.get(pk=registration.pk)
    now = timezone.now()
    if registration.fee <= 0 or registration.paid_at or registration.withdrawn_at or competition.status == "canceled" or (
        not registration.director_added and not registration.division.registration_is_open
    ):
        raise ValidationError("This registration does not have a payable balance.")
    if not registration.acknowledged_at:
        if not acknowledged:
            raise ValidationError("Acknowledge the nonrefundable fee policy before checking out.")
        registration.acknowledged_at = now
        registration.save(update_fields=["acknowledged_at"])
    gateway = client()
    verify_capacity(competition, registration.division, now, exclude=registration.pk)
    payment, _ = Payment.objects.get_or_create(registration=registration, defaults={"amount_cents": int(registration.fee * 100)})
    if payment.state != "pending":
        raise ValidationError("This registration already has a completed payment or needs director review.")
    if payment.checkout_id:
        existing = gateway.v1.checkout.sessions.retrieve(payment.checkout_id)
        if existing.status == "complete":
            raise ValidationError("Checkout is complete and awaiting payment confirmation.")
        if existing.status == "open":
            return existing.url
    if not payment.expires_at or payment.checkout_id or payment.expires_at <= now:
        payment.expires_at = now + timezone.timedelta(minutes=60)
        payment.checkout_id = None
        payment.checkout_url = ""
        payment.save()
    registration.reservation_expires_at = payment.expires_at
    registration.save(update_fields=["reservation_expires_at"])
    return payment.pk


def checkout(registration, actor, success_url, cancel_url, acknowledged=False):
    target = prepare_checkout(registration, actor, acknowledged)
    if isinstance(target, str):
        return target
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=target)
        if payment.checkout_url:
            return payment.checkout_url
        checkout_session = client().v1.checkout.sessions.create({
            "mode": "payment", "payment_method_types": ["card"],
            "success_url": success_url, "cancel_url": cancel_url,
            "expires_at": int(payment.expires_at.timestamp()),
            "metadata": {"payment_id": str(payment.pk), "registration_id": str(registration.pk)},
            "line_items": [{
                "quantity": 1,
                "price_data": {
                    "currency": payment.currency, "unit_amount": payment.amount_cents,
                    "product_data": {"name": f"{registration.competition} registration"},
                },
            }],
        }, options={"idempotency_key": f"individual-payment-{payment.pk}-{int(payment.expires_at.timestamp())}"})
        payment.checkout_id, payment.checkout_url = checkout_session.id, checkout_session.url
        payment.expires_at = datetime.fromtimestamp(checkout_session.expires_at, UTC)
        payment.save()
        return payment.checkout_url


@transaction.atomic
def receive(event):
    event_type = event["type"]
    data = event["data"]["object"]
    if event_type in {"refund.updated", "refund.created", "refund.failed"}:
        refund = Refund.objects.filter(external_id=data["id"]).select_related("payment__registration").first()
        if not refund:
            raise ValidationError("Refund record is unavailable.")
        Competition.objects.select_for_update().get(pk=refund.payment.registration.competition_id)
        payment = Payment.objects.select_for_update().get(pk=refund.payment_id)
        _, created = WebhookEvent.objects.get_or_create(external_id=event["id"])
        if created:
            live = client().v1.refunds.retrieve(data["id"])
            update_refund(refund, payment, live.status)
        return
    if event_type not in {"checkout.session.completed", "checkout.session.async_payment_succeeded"} or data.get("payment_status") != "paid":
        return
    payment = Payment.objects.filter(pk=data.get("metadata", {}).get("payment_id")).select_related("registration").first()
    if payment is None:
        raise ValidationError("Payment record is unavailable.")
    Competition.objects.select_for_update().get(pk=payment.registration.competition_id)
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    _, created = WebhookEvent.objects.get_or_create(external_id=event["id"])
    if not created:
        return
    if (data["id"] != payment.checkout_id or data["amount_total"] != payment.amount_cents
        or data["currency"] != payment.currency or data["metadata"].get("registration_id") != str(payment.registration_id)
        or not data.get("payment_intent")):
        raise ValidationError("Checkout did not match the individual payment obligation.")
    if payment.state != "pending":
        return
    registration = Registration.objects.get(pk=payment.registration_id)
    payment.intent_id = data["payment_intent"]
    now = timezone.now()
    try:
        if registration.withdrawn_at:
            raise ValidationError("The registration was withdrawn.")
        verify_capacity(registration.competition, registration.division, now, exclude=registration.pk)
    except ValidationError:
        payment.state = "payment_review"
        text = "Your payment was received and needs director review before your spot can be confirmed."
    else:
        payment.state = "paid"
        registration.paid_at = now
        registration.save(update_fields=["paid_at"])
        text = "Your registration payment was confirmed."
    payment.save()
    Notification.objects.create(user=registration.player, text=text, url="/payments/")


def update_refund(refund, payment, state):
    if refund.state != state:
        refund.state = state
        refund.save(update_fields=["state"])
    settled = payment.refunded_cents
    if settled >= payment.amount_cents:
        payment.state = "refunded"
        Registration.objects.filter(pk=payment.registration_id).update(paid_at=None)
    elif payment.refunds.exclude(state__in=["succeeded", "failed", "canceled"]).exists():
        payment.state = "refund_pending"
    elif settled:
        payment.state = "partial_refund"
    elif payment.registration.paid_at:
        payment.state = "paid"
    else:
        payment.state = "payment_review"
    payment.save(update_fields=["state"])
    Notification.objects.create(user_id=payment.registration.player_id, text=f"Your exceptional registration refund is {state}.", url="/payments/")


def refund_payment(payment, actor, reason, amount_cents=None):
    from MainApp.services.access import require_manager
    if not actor.has_perm("payments.add_refund"):
        raise PermissionDenied
    require_manager(actor, payment.registration.competition)
    if not reason.strip():
        raise ValidationError("Enter the reason for this exceptional refund.")
    with transaction.atomic():
        Competition.objects.select_for_update().get(pk=payment.registration.competition_id)
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        remaining = payment.refundable_cents
        amount_cents = remaining if amount_cents is None else amount_cents
        if payment.state not in {"paid", "partial_refund", "refund_pending", "payment_review"} or not payment.intent_id:
            raise ValidationError("This payment cannot be refunded.")
        if not isinstance(amount_cents, int) or not 0 < amount_cents <= remaining:
            raise ValidationError("The refund amount must be within the remaining refundable balance.")
        sequence = payment.refunds.count() + 1
        result = client().v1.refunds.create({"payment_intent": payment.intent_id, "amount": amount_cents},
                                           options={"idempotency_key": f"exceptional-refund-{payment.pk}-{sequence}"})
        refund = Refund.objects.create(actor=actor, payment=payment, reason=reason, amount_cents=amount_cents,
                                       external_id=result.id, state=result.status)
        update_refund(refund, payment, result.status)
        AuditLog.objects.create(actor=actor, competition=payment.registration.competition, action="exceptional_refund",
                                details={"payment": payment.pk, "reason": reason, "state": result.status,
                                         "amount_cents": amount_cents, "refund": refund.pk})
