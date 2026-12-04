from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand
from django.db import transaction


ROLE_PERMISSIONS = {
    "Competition Creators": [("MainApp", "add_competition")],
    "Organization Directors": [("MainApp", "add_competition"), ("MainApp", "manage_all_competitions")],
    "Facility Managers": [
        ("MainApp", f"{action}_{model}")
        for model in ("facility", "court")
        for action in ("add", "change", "view")
    ],
    "Payment Reviewers": [("payments", "view_payment")],
    "Exceptional Refund Managers": [("payments", "view_payment"), ("payments", "add_refund")],
}


class Command(BaseCommand):
    help = "Set up reusable competition, facility and financial permission groups."

    @transaction.atomic
    def handle(self, *args, **options):
        for name, codenames in ROLE_PERMISSIONS.items():
            group, _ = Group.objects.get_or_create(name=name)
            permissions = [Permission.objects.get(content_type__app_label=app, codename=code) for app, code in codenames]
            group.permissions.add(*permissions)
        self.stdout.write(self.style.SUCCESS("Permission groups are ready. Assign users through Django administration."))
