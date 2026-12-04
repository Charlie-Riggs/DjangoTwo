from django.conf import settings
from django.db import models

from MainApp.models import Skill


class PlayerProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="player_profile")
    phone = models.CharField(max_length=30, blank=True)
    picture = models.ImageField(upload_to="profiles/", blank=True)
    skill = models.CharField(max_length=16, choices=Skill.choices, blank=True)
    gender = models.CharField(max_length=12, choices=[("man", "Man"), ("woman", "Woman"), ("other", "Other")], blank=True)
