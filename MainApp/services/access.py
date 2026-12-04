from django.core.exceptions import PermissionDenied
from django.db.models import Q

from MainApp.models import Competition


def managed_competitions(user):
    if not user.is_authenticated:
        return Competition.objects.none()
    if user.has_perm("MainApp.manage_all_competitions"):
        return Competition.objects.all()
    return Competition.objects.filter(Q(owner=user) | Q(administrators=user)).distinct()


def require_manager(user, competition):
    if not managed_competitions(user).filter(pk=competition.pk).exists():
        raise PermissionDenied


def can_create(user):
    return user.has_perm("MainApp.add_competition")
