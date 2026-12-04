from django.conf import settings
from django.db import models


class Conversation(models.Model):
    actor = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)


class Message(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=9)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


class ToolExecution(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE)
    name = models.CharField(max_length=80)
    succeeded = models.BooleanField()
    result = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


class PendingAction(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    competition = models.ForeignKey("MainApp.Competition", on_delete=models.CASCADE)
    action = models.CharField(max_length=30)
    schedule = models.ForeignKey("MainApp.ScheduleVersion", null=True, on_delete=models.CASCADE)
    payload = models.JSONField(default=dict, blank=True)
    snapshot = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    state = models.CharField(max_length=12, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)
