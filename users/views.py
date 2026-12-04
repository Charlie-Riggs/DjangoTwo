from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.urls import reverse
from django.shortcuts import redirect, render

from users.forms import AccountForm, ProfileForm, SignupForm
from users.models import PlayerProfile


def signup(request):
    form = SignupForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            user = form.save()
            PlayerProfile.objects.create(user=user)
        login(request, user)
        return redirect("profile")
    return render(request, "form.html", {"title": "Create an account", "form": form, "button": "Create account", "back_url": reverse("login")})


@login_required
def profile(request):
    instance, _ = PlayerProfile.objects.get_or_create(user=request.user)
    data = request.POST if request.method == "POST" else None
    account = AccountForm(data, instance=request.user)
    preferences = ProfileForm(data, request.FILES or None, instance=instance)
    if request.method == "POST" and account.is_valid() and preferences.is_valid():
        with transaction.atomic():
            account.save()
            preferences.save()
        return redirect("dashboard")
    return render(request, "form.html", {"title": "Your profile", "form": account, "extra_form": preferences, "button": "Save profile", "back_url": reverse("dashboard")})
