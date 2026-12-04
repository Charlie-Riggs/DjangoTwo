from decimal import Decimal

from django.conf import settings
from django.db import models


class Payment(models.Model):
    registration = models.OneToOneField("MainApp.Registration", on_delete=models.PROTECT)
    amount_cents = models.PositiveIntegerField(default=0)
    currency = models.CharField(max_length=3, default="usd")
    checkout_id = models.CharField(max_length=255, unique=True, null=True)
    checkout_url = models.URLField(max_length=2048, blank=True)
    expires_at = models.DateTimeField(null=True)
    intent_id = models.CharField(max_length=255, unique=True, null=True)
    state = models.CharField(max_length=16, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def amount(self):
        return Decimal(self.amount_cents) / 100

    @property
    def refunded_cents(self):
        return sum(item.amount_cents for item in self.refunds.all() if item.state == "succeeded")

    @property
    def refundable_cents(self):
        committed = sum(item.amount_cents for item in self.refunds.all() if item.state not in {"failed", "canceled"})
        return self.amount_cents - committed

    @property
    def refunded_amount(self):
        return Decimal(self.refunded_cents) / 100

    @property
    def refundable_amount(self):
        return Decimal(self.refundable_cents) / 100


class WebhookEvent(models.Model):
    external_id = models.CharField(max_length=255, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Refund(models.Model):
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="refunds")
    amount_cents = models.PositiveIntegerField(default=0)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.TextField()
    external_id = models.CharField(max_length=255, unique=True)
    state = models.CharField(max_length=20)
    created_at = models.DateTimeField(auto_now_add=True)
