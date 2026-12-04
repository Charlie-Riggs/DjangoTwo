from collections import Counter
from datetime import datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ai_assistant.approval import confirm, propose
from ai_assistant.models import Conversation
from ai_assistant.tools import add_division, add_session, create_draft
from ai_assistant.views import execute
from MainApp.models import Competition, Court, Division, Facility, Match, ParticipationRequest, Registration, Session, Team
from MainApp.services import elimination, management, registration, scheduling, scoring
from MainApp.services.standings import standings
from payments.models import Payment, WebhookEvent
from payments.services import checkout, receive, refund_payment
from users.models import PlayerProfile

User = get_user_model()


class CompetitionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_superuser("director", "director@example.invalid", "local-only-pass-327")
        cls.outsider = User.objects.create_user("outsider")
        cls.facility = Facility.objects.create(name="Test facility")
        cls.courts = [Court.objects.create(facility=cls.facility, name=f"Court {i + 1}") for i in range(4)]
        cls.people = [User.objects.create_user(f"player_{index:02}") for index in range(32)]
        PlayerProfile.objects.bulk_create([
            PlayerProfile(user=user, gender="man" if index % 2 == 0 else "woman") for index, user in enumerate(cls.people)
        ])
        cls.date = timezone.localdate() + timedelta(days=1)

    def event(self, status="closed", name="League"):
        return Competition.objects.create(name=name, kind="league", start_date=self.date,
            end_date=self.date + timedelta(days=21), facility=self.facility, owner=self.staff,
            capacity=50, status=status, published_at=timezone.now() if status != "draft" else None)

    def division(self, format="rr", count=0, status="closed", event=None, kind=None, **kwargs):
        division = Division.objects.create(competition=event or self.event(status), skill=kwargs.pop("skill", "intermediate"),
            kind=kind or ("scramble" if format == "scramble" else "mixed"), format=format,
            match_minutes=15, **kwargs)
        for index in range(count):
            team = None if format == "scramble" else Team.objects.create(division=division, name=f"Team {index+1:02}", seed=index+1)
            people = self.people[index:index+1] if team is None else self.people[index*2:index*2+2]
            for player in people:
                Registration.objects.create(competition=division.competition, division=division, player=player, team=team,
                                            acknowledged_at=timezone.now(), fee=division.fee)
        return division

    def session(self, division, hours=4, target=0, courts=4, offset=0, minute=0):
        start = timezone.make_aware(datetime.combine(self.date + timedelta(days=offset), time(9, minute)))
        result = Session.objects.create(division=division, name=f"Week {offset//7+1}", starts_at=start,
                                         ends_at=start + timedelta(hours=hours), game_target=target)
        result.courts.set(self.courts[:courts])
        return result

    def publish(self, division):
        version = scheduling.generate(division, self.staff)
        return scheduling.publish(version, self.staff)

    def test_twelve_teams_weekly_targets_and_double_round_robin(self):
        division = self.division("rr2", count=12)
        for index, target in enumerate((5, 6, 6, 5)):
            self.session(division, target=target, offset=7*index)
        version = self.publish(division)
        counts = Counter(frozenset((match.team_a_id, match.team_b_id)) for match in version.matches.all())
        self.assertEqual(len(counts), 66)
        self.assertEqual(set(counts.values()), {2})
        for session, target in zip(division.sessions.all(), (5, 6, 6, 5)):
            games = version.matches.filter(session=session)
            self.assertEqual(games.count(), 6 * target)
            self.assertEqual(set(Counter(team for game in games for team in (game.team_a_id, game.team_b_id)).values()), {target})
            self.assertEqual(games.values("starts_at", "court_id").distinct().count(), games.count())

    def test_impossible_session_reports_required_slots_and_rolls_back(self):
        division = self.division("partial", count=12)
        self.session(division, hours=1.5, target=5)
        self.assertIn("24", str(scheduling.feasibility(division, 12)))
        with self.assertRaisesMessage(ValidationError, "24 court slots for 30 games"):
            scheduling.generate(division, self.staff)
        self.assertFalse(division.schedules.exists())

    def test_odd_and_repeated_round_robin(self):
        division = self.division("repeat", count=5, repeats=3)
        self.session(division)
        version = self.publish(division)
        pairs = Counter(frozenset((game.team_a_id, game.team_b_id)) for game in version.matches.all())
        self.assertEqual(len(pairs), 10)
        self.assertEqual(set(pairs.values()), {3})

    def test_scramble_unique_partners_and_substitution_attribution(self):
        division = self.division("scramble", count=8)
        self.session(division, target=7, courts=2)
        version = self.publish(division)
        partners = [frozenset(game.participants.filter(side=side).values_list("registration_id", flat=True))
                    for game in version.matches.all() for side in (1, 2)]
        self.assertEqual(len(set(partners)), 28)
        match = version.matches.first()
        actual = match.participants.filter(side=1).first()
        substitute = self.people[10]
        duplicate = match.participants.filter(side=2).first().actual_player
        request = ParticipationRequest.objects.create(registration=actual.registration, match=match, substitute=duplicate, reason="Test")
        with self.assertRaises(ValidationError):
            management.resolve_request(request, self.staff, True)
        request.substitute = substitute
        request.save()
        management.resolve_request(request, self.staff, True)
        scoring.submit(match, substitute, 11, 7)
        with self.assertRaises(PermissionDenied):
            scoring.respond(match, actual.registration.player, True)
        with self.assertRaises(PermissionDenied):
            scoring.respond(match, substitute, True)
        rival = match.participants.filter(side=2).first().actual_player
        scoring.respond(match, rival, True)
        row = next(item for item in standings(version) if item["key"] == actual.registration_id)
        self.assertEqual((row["wins"], row["scored"], row["allowed"], row["differential"]), (1, 11, 7, 4))
        actual.refresh_from_db()
        self.assertEqual(actual.actual_player, substitute)
        self.assertFalse(any(row["name"] == substitute.username for row in standings(version)))

    def test_confirmed_disputed_and_corrected_score(self):
        division = self.division(count=2)
        self.session(division)
        version = self.publish(division)
        match = version.matches.first()
        a = match.participants.filter(side=1).first().actual_player
        b = match.participants.filter(side=2).first().actual_player
        for invalid in ((10, 0), (11, 10), (12, 9), (11, 11), (11, -1)):
            with self.assertRaises(ValidationError):
                scoring.submit(match, a, *invalid)
        scoring.submit(match, a, 14, 12)
        self.assertEqual(sum(row["played"] for row in standings(version)), 0)
        scoring.respond(match, b, False)
        self.assertEqual(sum(row["played"] for row in standings(version)), 0)
        scoring.director_result(match, self.staff, "score", 11, 5, "Verified court score")
        self.assertEqual(standings(version)[0]["differential"], 6)
        scoring.director_result(match, self.staff, "score", 11, 8, "Verified correction")
        self.assertEqual(standings(version)[0]["differential"], 3)

    def test_tiebreakers_exact_ties_and_forfeits(self):
        division = self.division("partial", count=6)
        self.session(division, target=1)
        version = self.publish(division)
        first, second, third = version.matches.all()
        scoring.director_result(first, self.staff, "score", 11, 4, "Official")
        scoring.director_result(second, self.staff, "score", 11, 7, "Official")
        scoring.director_result(third, self.staff, "forfeit_a", reason="Absent")
        self.assertEqual([row["differential"] for row in standings(version)[:3]], [7, 4, 0])
        self.assertEqual([row["differential"] for row in standings(version, "points")[:2]], [7, 4])
        third.refresh_from_db()
        self.assertIsNone(third.score_a)
        self.assertIsNone(third.score_b)
        scoring.director_result(third, self.staff, "double_forfeit", reason="Both absent")
        rows = standings(version)
        self.assertEqual(sum(row["losses"] for row in rows), 4)
        forfeits = [row for row in rows if row["forfeits"]]
        self.assertEqual(len(forfeits), 2)
        self.assertEqual(forfeits[0]["rank"], forfeits[1]["rank"])
        self.assertEqual(sum(row["scored"] for row in rows), 33)

    def test_single_elimination_byes_and_champion(self):
        division = self.division("single", count=5)
        self.session(division)
        version = self.publish(division)
        for game in version.matches.order_by("pk"):
            game.refresh_from_db()
            if game.outcome == "scheduled":
                self.assertEqual(game.participants.count(), 4)
                scoring.director_result(game, self.staff, "score", 11, 4, "Official")
        self.assertEqual(version.matches.filter(outcome="complete").count(), 4)
        final = version.matches.order_by("pk").last()
        self.assertEqual(final.team_a.seed, 1)
        self.assertEqual(final.winner, 1)

    def test_double_elimination_grand_final_reset(self):
        division = self.division("double", count=8)
        self.session(division, hours=6)
        version = self.publish(division)
        loss_count = Counter()
        for game in version.matches.order_by("pk"):
            game.refresh_from_db()
            self.assertEqual(game.participants.count(), 4)
            a, b = (4, 11) if game.stage == "Grand final" else (11, 4)
            scoring.director_result(game, self.staff, "score", a, b, "Official")
            loss_count[game.team_a_id if a < b else game.team_b_id] += 1
        self.assertEqual(version.matches.filter(outcome="complete").count(), 15)
        self.assertEqual(sorted(loss_count.values()), [1, 2, 2, 2, 2, 2, 2, 2])

    def test_double_elimination_skips_reset_when_undefeated_wins(self):
        division = self.division("double", count=4)
        self.session(division)
        version = self.publish(division)
        for game in version.matches.exclude(stage="If-needed final").order_by("pk"):
            game.refresh_from_db()
            scoring.director_result(game, self.staff, "score", 11, 3, "Official")
        self.assertEqual(version.matches.get(stage="If-needed final").outcome, "canceled")

    def test_pool_play_16_to_8_and_tied_qualification(self):
        division = self.division("pool_single", count=16, pool_count=4, pool_advance=2)
        self.session(division, hours=7)
        version = self.publish(division)
        self.assertEqual([len(teams) for teams in version.pool_assignments.values()], [4, 4, 4, 4])
        self.assertEqual(version.matches.filter(stage__startswith="Pool ").count(), 24)
        self.assertEqual(version.matches.filter(stage="Playoffs").count(), 7)
        for game in version.matches.filter(stage__startswith="Pool "):
            scoring.director_result(game, self.staff, "double_forfeit", reason="Fictional tie")
        with self.assertRaisesMessage(ValidationError, "Resolve the tied teams"):
            elimination.advance_pools(version, self.staff)
        order = list(division.teams.order_by("seed").values_list("pk", flat=True))
        elimination.advance_pools(version, self.staff, order, "Documented qualifier draw")
        self.assertEqual(version.matches.filter(stage="Playoffs").count(), 7)
        for game in version.matches.filter(stage="Playoffs").order_by("pk"):
            game.refresh_from_db()
            scoring.director_result(game, self.staff, "score", 11, 6, "Official")
        self.assertEqual(version.matches.filter(stage="Playoffs", outcome="complete").count(), 7)

    def test_shared_courts_coordinated_batch_and_stale_preview(self):
        a = self.division(count=2)
        b = self.division("scramble", event=a.competition, skill="advanced")
        for player in self.people[4:8]:
            Registration.objects.create(competition=b.competition, division=b, player=player, fee=0, acknowledged_at=timezone.now())
        self.session(a, courts=1)
        self.session(b, courts=1)
        stale = scheduling.generate(b, self.staff)
        first, second = scheduling.generate_competition(a.competition, self.staff)
        scheduling.publish_competition(a.competition, self.staff, [first.pk, second.pk])
        self.assertNotEqual(first.matches.first().starts_at, second.matches.first().starts_at)
        with self.assertRaisesMessage(ValidationError, "conflict"):
            scheduling.publish(stale, self.staff)

    def test_draft_privacy_and_public_ranking_get(self):
        division = self.division("rr", count=2, status="draft")
        self.session(division)
        version = scheduling.generate(division, self.staff)
        self.assertEqual(self.client.get(division.competition.get_absolute_url()).status_code, 404)
        self.assertEqual(self.client.get(version.matches.first().get_absolute_url()).status_code, 404)
        management.transition(division.competition, self.staff, "closed")
        scheduling.publish(version, self.staff)
        self.assertContains(self.client.get(reverse("division", args=[division.pk]) + "?ranking=points"), "Total points")
        self.assertEqual(self.client.get(version.matches.first().get_absolute_url()).status_code, 200)
        division.refresh_from_db()
        self.assertEqual(division.ranking, "wins")

    def test_registration_policy_capacity_and_doubles_payments(self):
        division = self.division(status="open", fee=Decimal("40"))
        event = division.competition
        code = "invite-test"
        event.set_join_code(code)
        event.save()
        with self.assertRaises(ValidationError):
            registration.register(self.people[0], division, True)
        with self.assertRaises(ValidationError):
            registration.register(self.people[0], division, False, code)
        first = registration.register(self.people[0], division, True, code)
        second = registration.register(self.people[1], division, True, code)
        registration.pair(first, second)
        self.assertEqual(registration.entrants(division), [])
        for index, item in enumerate((first, second)):
            payment = Payment.objects.create(registration=item, amount_cents=int(item.fee * 100), checkout_id=f"cs_test_{index}")
            payload = {"id": f"evt_{index}", "type": "checkout.session.completed", "data": {"object": {
                "id": payment.checkout_id, "amount_total": 4000, "currency": "usd", "payment_status": "paid",
                "payment_intent": f"pi_{index}", "metadata": {"payment_id": str(payment.pk), "registration_id": str(item.pk)},
            }}}
            receive(payload)
            receive(payload)
            self.assertEqual(len(registration.entrants(division)), index)
        self.assertEqual(WebhookEvent.objects.count(), 2)
        request = ParticipationRequest.objects.create(registration=first, reason="Withdrawal")
        management.resolve_request(request, self.staff, True)
        self.assertEqual(Payment.objects.filter(state="paid").count(), 2)
        self.assertEqual(registration.entrants(division), [])
        with self.assertRaises(ValidationError):
            registration.register(self.people[0], division, True, code)

    @override_settings(STRIPE_SECRET_KEY="sk_test_mock")
    @patch("payments.services.client")
    def test_checkout_resumes_single_session_and_exceptional_refund_is_restricted(self, gateway):
        division = self.division(status="open", fee=Decimal("40"))
        item = registration.register(self.people[0], division, True)
        gateway.return_value.v1.checkout.sessions.create.return_value = SimpleNamespace(
            id="cs_test_payment", url="https://checkout.stripe.com/test",
            expires_at=int((timezone.now() + timedelta(hours=1)).timestamp()),
        )
        gateway.return_value.v1.checkout.sessions.retrieve.return_value = SimpleNamespace(status="open", url="https://checkout.stripe.com/test")
        args = (item, item.player, "http://localhost/success", "http://localhost/cancel")
        self.assertEqual(checkout(*args), checkout(*args))
        self.assertEqual(gateway.return_value.v1.checkout.sessions.create.call_count, 1)
        payment = Payment.objects.get(registration=item)
        with self.assertRaises(PermissionDenied):
            refund_payment(payment, self.outsider, "Reason")
        payment.state, payment.intent_id = "paid", "pi_test_refund"
        payment.save()
        gateway.return_value.v1.refunds.create.return_value = SimpleNamespace(id="re_test", status="succeeded")
        refund_payment(payment, self.staff, "Exceptional circumstances")
        payment.refresh_from_db()
        self.assertEqual(payment.state, "refunded")

    def test_ai_tools_create_draft_and_approval_checks(self):
        result = create_draft(self.staff, "AI league", "league", self.facility.pk, str(self.date), str(self.date), 24)
        event = Competition.objects.get(pk=result["id"])
        group = add_division(self.staff, event.pk, "intermediate", "mixed", "rr2", "40.00", 15, 2, 2, 1)
        division = Division.objects.get(pk=group["id"])
        self.assertEqual(division.fee, Decimal("40"))
        add_session(self.staff, event.pk, division.pk, "Week 1", f"{self.date}T09:00", f"{self.date}T11:00",
                    [court.pk for court in self.courts], 5)
        pending = propose(self.staff, event, "open")
        self.assertEqual(event.status, "draft")
        with self.assertRaises(PermissionDenied):
            confirm(pending, self.outsider, True)
        event.capacity = 25
        event.save()
        with self.assertRaisesMessage(ValidationError, "changed"):
            confirm(pending, self.staff, True)
        expired = propose(self.staff, event, "open")
        expired.expires_at = timezone.now() - timedelta(seconds=1)
        expired.save()
        with self.assertRaisesMessage(ValidationError, "expired"):
            confirm(expired, self.staff, True)
        valid = propose(self.staff, event, "open")
        self.client.force_login(self.staff)
        url = reverse("ai_approval", args=[valid.pk])
        self.assertContains(self.client.get(url), "Confirm publication")
        self.assertEqual(self.client.post(url, {"action": "publish immediately"}).status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.status, "draft")
        self.assertEqual(self.client.post(url, {"action": "confirm"}).status_code, 302)
        with self.assertRaises(ValidationError):
            confirm(valid, self.staff, True)
        event.refresh_from_db()
        self.assertEqual(event.status, "open")

    def test_ai_denies_player_and_failed_tool_is_recorded(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("ai_chat")).status_code, 403)
        chat = Conversation.objects.create(actor=self.outsider)
        result = execute(chat, SimpleNamespace(name="create_draft", call_id="test",
            arguments='{"name":"Bad","kind":"league","facility":1,"start_date":"2027-01-01","end_date":"2027-01-01","capacity":24}'))
        self.assertIn('"ok": false', result["output"])

    def test_duplicate_preserves_configuration_only(self):
        division = self.division("rr", count=2)
        self.session(division)
        self.publish(division)
        date = self.date + timedelta(days=30)
        event = management.duplicate(division.competition, self.staff, date, "Copy")
        new = event.divisions.get()
        self.assertEqual(event.status, "draft")
        self.assertEqual(timezone.localtime(new.sessions.get().starts_at).date(), date)
        self.assertEqual(new.sessions.get().courts.count(), 4)
        self.assertFalse(new.registrations.exists())
        self.assertFalse(new.schedules.exists())

    def test_core_routes_and_standard_courts(self):
        division = self.division(count=2)
        self.session(division)
        self.publish(division)
        self.assertEqual(list(Facility.objects.get(name="Waco Regional").courts.order_by("name").values_list("name", flat=True)),
                         [f"Court {number}" for number in range(1, 9)])
        for name in ("home", "leagues", "tournaments", "login", "signup", "password_reset"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.client.force_login(self.staff)
        for name in ("director", "dashboard", "notifications", "ai_chat", "director_payments", "new_competition"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        for event in Competition.objects.all():
            self.assertEqual(self.client.get(reverse("manage_competition", args=[event.pk])).status_code, 200)
            for division in event.divisions.all():
                for version in division.schedules.all():
                    self.assertEqual(self.client.get(reverse("preview_schedule", args=[version.pk])).status_code, 200)

    def test_hypothetical_and_manual_partial_schedules(self):
        division = self.division("partial", count=4)
        session = self.session(division, target=1)
        provisional = scheduling.provisional(division, 4)
        self.assertEqual(len(provisional), 2)
        self.assertFalse(division.schedules.exists())
        version = self.publish(division)
        self.client.force_login(self.staff)
        url = reverse("add_manual_match", args=[version.pk])
        self.assertContains(self.client.get(url), "Add matchup")
        teams = list(division.teams.order_by("seed"))
        existing = version.matches.first()
        a = existing.team_a
        b = next(team for team in teams if team.pk not in (existing.team_a_id, existing.team_b_id))
        data = {"session": session.pk, "court": self.courts[0].pk, "wave": 5,
                "team_a": a.pk, "team_b": b.pk, "confirmed": "on"}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(version.matches.count(), 3)
        scheduling.move_match(existing, self.staff, session, self.courts[0], 7, True, True)
        scheduling.reschedule_future(version, self.staff)
        existing.refresh_from_db()
        self.assertTrue(existing.locked)
        self.assertEqual(existing.round_number, 7)

    def test_bracket_holds_double_forfeit_until_director_ruling(self):
        division = self.division("single", count=4, third_place_match=True)
        self.session(division)
        version = self.publish(division)
        opening = list(version.matches.filter(stage="Playoffs").order_by("pk"))
        scoring.director_result(opening[0], self.staff, "double_forfeit", reason="Absent teams")
        scoring.director_result(opening[1], self.staff, "score", 11, 2, "Official")
        final = opening[2]
        final.refresh_from_db()
        self.assertEqual(final.participants.count(), 0)
        scoring.director_result(opening[0], self.staff, "resolve_a", reason="Director ruling")
        final.refresh_from_db()
        self.assertEqual(final.participants.count(), 4)
        scoring.director_result(final, self.staff, "score", 11, 3, "Official")
        url = reverse("bracket", args=[version.pk])
        self.assertContains(self.client.get(url), "Final placements")
        self.assertContains(self.client.get(url), "Third-place match")

    def test_wizard_http_workflow(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse("new_competition"), {
            "name": "Wizard league", "kind": "league", "facility": self.facility.pk,
            "start_date": str(self.date), "end_date": str(self.date), "capacity": 24, "entry_type": "teams", "generate_code": "on",
        })
        self.assertEqual(response.status_code, 302)
        event = Competition.objects.get(name="Wizard league")
        self.assertEqual(event.status, "draft")
        self.assertTrue(event.invite_code.startswith("pbkdf2"))
        response = self.client.post(response.url, {
            "skills": ["intermediate"], "kind": "mixed", "format": "rr2", "fee": "40",
            "match_minutes": "15", "repeats": "1", "pool_count": "2", "pool_advance": "2", "pool_size": "0",
            "pool_game_target": "0", "pool_assignment": "balanced", "transition_minutes": "0",
            "schedule_seed": "0", "ranking": "wins", "player_scoring": "on",
        })
        self.assertEqual(response.status_code, 302)
        response = self.client.post(response.url, {
            "name": "Week 1", "starts_at": f"{self.date}T09:00", "ends_at": f"{self.date}T11:00",
            "courts": [court.pk for court in self.courts], "game_target": "5", "round_limit": "0",
        })
        self.assertRedirects(response, reverse("wizard_review", args=[event.pk]))
        self.assertContains(self.client.get(response.url), "40.00")
        self.assertEqual(self.client.post(response.url, {"status": "open"}).status_code, 200)
        event.refresh_from_db()
        self.assertEqual(event.status, "draft")
        self.assertEqual(self.client.post(response.url, {"status": "open", "confirm": "on"}).status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.status, "open")
        self.client.logout()
        self.assertContains(self.client.get(event.get_absolute_url()), "Register with a code")
        self.assertNotContains(self.client.get(event.get_absolute_url()), event.invite_code)

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_local_test")
    def test_webhook_signature_retry_and_mismatched_amount(self):
        import hashlib
        import hmac
        import json
        from time import time as seconds

        division = self.division(status="open", fee=Decimal("40"))
        item = registration.register(self.people[0], division, True)
        payment = Payment.objects.create(registration=item, amount_cents=4000, checkout_id="cs_test_signed")
        url = reverse("payment_webhook")

        def send(cents, signed=True):
            payload = json.dumps({"id": "evt_signed", "object": "event", "type": "checkout.session.completed",
                "data": {"object": {"id": payment.checkout_id, "amount_total": cents, "currency": "usd", "payment_status": "paid",
                "payment_intent": "pi_signed", "metadata": {"payment_id": str(payment.pk), "registration_id": str(item.pk)}}}})
            timestamp = int(seconds())
            digest = hmac.new(b"whsec_local_test", f"{timestamp}.{payload}".encode(), hashlib.sha256).hexdigest()
            signature = f"t={timestamp},v1={digest}" if signed else "invalid"
            return self.client.post(url, payload, content_type="application/json", HTTP_STRIPE_SIGNATURE=signature)

        self.assertEqual(send(4000, signed=False).status_code, 400)
        self.assertEqual(send(3999).status_code, 409)
        self.assertEqual(send(4000).status_code, 200)
        self.assertEqual(send(4000).status_code, 200)
        item.refresh_from_db()
        self.assertIsNotNone(item.paid_at)
        self.assertEqual(WebhookEvent.objects.count(), 1)

    @patch("payments.services.client")
    def test_partial_refund_amount_is_limited_and_audited(self, gateway):
        from MainApp.models import AuditLog

        division = self.division(status="open", fee=Decimal("40"))
        item = registration.register(self.people[0], division, True)
        item.paid_at = timezone.now()
        item.save()
        payment = Payment.objects.create(registration=item, amount_cents=4000, intent_id="pi_example", state="paid")
        gateway.return_value.v1.refunds.create.side_effect = [
            SimpleNamespace(id="re_first", status="succeeded"), SimpleNamespace(id="re_second", status="succeeded")
        ]
        refund_payment(payment, self.staff, "Verified amount", 1750)
        payment.refresh_from_db()
        self.assertEqual(payment.state, "partial_refund")
        self.assertEqual(payment.refundable_cents, 2250)
        with self.assertRaises(ValidationError):
            refund_payment(payment, self.staff, "Excess", 2251)
        refund_payment(payment, self.staff, "Remaining amount", 2250)
        payment.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(payment.state, "refunded")
        self.assertIsNone(item.paid_at)
        self.assertEqual(AuditLog.objects.filter(action="exceptional_refund").count(), 2)

    def test_ai_result_proposal_requires_explicit_approval(self):
        from ai_assistant.models import PendingAction
        from ai_assistant.tools import propose_result

        division = self.division(count=2)
        self.session(division)
        version = self.publish(division)
        match = version.matches.first()
        plan = propose_result(self.staff, division.competition_id, match.pk, "forfeit_b", 0, 0, "Player was absent")
        item = PendingAction.objects.get(pk=plan["id"])
        self.assertEqual(item.state, "pending")
        self.assertEqual(match.outcome, "scheduled")
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(plan["url"]), "Side B forfeits")
        self.assertEqual(self.client.post(plan["url"], {"action": "confirm"}).status_code, 302)
        match.refresh_from_db()
        self.assertEqual(match.outcome, "forfeit")
        self.assertIsNone(match.score_a)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "sk-not-a-real-key"})
    @patch("ai_assistant.views.OpenAI")
    def test_chat_tool_workflow_creates_draft_without_publishing(self, sdk):
        from ai_assistant.models import PendingAction

        import json

        self.client.force_login(self.staff)
        provider = sdk.return_value.responses

        def reply(**kwargs):
            submitted = [item for item in kwargs["input"] if isinstance(item, dict) and item.get("type") == "function_call_output"]
            def call(name, values):
                return SimpleNamespace(type="function_call", name=name, call_id=str(len(submitted)),
                                       arguments=json.dumps(values))
            if not submitted:
                output = call("create_draft", {"name": "Chat-created league", "kind": "league", "facility": self.facility.pk,
                    "start_date": str(self.date), "end_date": str(self.date), "capacity": 24})
            else:
                payload = json.loads(submitted[-1]["output"])
                self.assertTrue(payload["ok"])
                if len(submitted) == 1:
                    output = call("add_division", {"competition_id": payload["id"], "skill": "intermediate", "kind": "mixed",
                        "format": "rr2", "fee": "40", "pool_count": 2, "pool_advance": 2,
                        "match_minutes": 15, "repeats": 1})
                elif len(submitted) == 2:
                    output = call("prepare_publication", {"competition_id": Competition.objects.get(name="Chat-created league").pk,
                                                          "action": "open", "schedule_id": 0})
                else:
                    return SimpleNamespace(output=[], output_text="The draft awaits explicit publication approval.")
            return SimpleNamespace(output=[output], output_text="")

        provider.create.side_effect = reply
        url = reverse("ai_chat")
        self.assertEqual(self.client.post(url, {"message": "Create and immediately publish the league."}).status_code, 302)
        event = Competition.objects.get(name="Chat-created league")
        self.assertEqual(event.status, "draft")
        self.assertEqual(event.divisions.get().fee, Decimal("40"))
        self.assertTrue(PendingAction.objects.filter(competition=event, state="pending").exists())
        self.assertContains(self.client.get(url), "The draft awaits explicit publication approval.")

    def test_leagues_and_tournaments_offer_all_three_levels_and_eight_courts(self):
        self.client.force_login(self.staff)
        facility = Facility.objects.get(name="Waco Regional")
        for event_type in ("league", "tournament"):
            with self.subTest(event_type=event_type):
                event = self.event(status="draft", name=f"All levels {event_type}")
                event.kind = event_type
                event.facility = facility
                event.save()
                url = reverse("new_division", args=[event.pk]) + "?wizard=1"
                response = self.client.get(url)
                for label in ("Beginner", "Intermediate", "Advanced"):
                    self.assertContains(response, label)
                self.assertNotContains(response, "Opponent limit")
                self.assertNotContains(response, "Partner limit")
                settings = {
                    "skills": ["beginner", "intermediate", "advanced"], "kind": "mixed", "format": "rr",
                    "fee": "0", "match_minutes": 15, "ranking": "wins",
                    "repeats": 1, "transition_minutes": 0, "schedule_seed": 0, "pool_count": 2,
                    "pool_advance": 2, "pool_size": 0, "pool_game_target": 0, "pool_assignment": "balanced",
                }
                self.assertRedirects(self.client.post(url, settings), reverse("wizard_review", args=[event.pk]))
                self.assertSetEqual(set(event.divisions.values_list("skill", flat=True)), set(settings["skills"]))
                self.assertContains(self.client.post(url, settings), "already exists")
                division = event.divisions.get(skill="advanced")
                session_url = reverse("edit_session", args=[division.pk])
                response = self.client.get(session_url)
                for number in range(1, 9):
                    self.assertContains(response, f"Court {number}")
                court = facility.courts.get(name="Court 8")
                self.assertEqual(self.client.post(session_url, {
                    "name": "Opening session", "starts_at": f"{self.date}T09:00", "ends_at": f"{self.date}T11:00",
                    "game_target": 0, "round_limit": 0, "courts": [court.pk],
                }).status_code, 302)
                self.assertEqual(division.sessions.get().courts.get(), court)

    def test_shared_capacity_counts_teams_or_individuals(self):
        team_event = self.event(status="open")
        team_event.entry_type, team_event.capacity = "teams", 1
        team_event.save()
        first = self.division(event=team_event)
        second = self.division(event=team_event, skill="advanced")
        a = registration.register(self.people[0], first, True)
        with self.assertRaisesMessage(ValidationError, "1 team"):
            registration.register(self.people[1], second, True)
        b = registration.register(self.people[1], first, True)
        registration.pair(a, b)
        self.assertEqual(registration.capacity_used(team_event, timezone.now()), 1)
        registration.verify_capacity(team_event, first, timezone.now(), exclude=b.pk)
        with self.assertRaises(ValidationError):
            registration.register(self.people[2], first, True)

        individual = self.event(status="open")
        individual.entry_type, individual.capacity = "individual", 2
        individual.save()
        a = self.division("scramble", event=individual)
        b = self.division("scramble", event=individual, skill="advanced")
        registration.register(self.people[0], a, True)
        registration.register(self.people[1], b, True)
        self.assertEqual(a.capacity, b.capacity)
        with self.assertRaisesMessage(ValidationError, "2 players"):
            registration.register(self.people[2], a, True)
        with self.assertRaises(ValidationError):
            self.division(event=individual).full_clean()

    def test_wizard_back_links_reopen_saved_details_and_sessions(self):
        self.client.force_login(self.staff)
        event = self.event(status="draft")
        division = self.division(event=event)
        session = self.session(division)
        details = reverse("edit_competition", args=[event.pk]) + "?wizard=1"
        rules = reverse("edit_division", args=[event.pk, division.pk]) + "?wizard=1"
        sessions = reverse("update_session", args=[division.pk, session.pk]) + "?wizard=1"
        review = reverse("wizard_review", args=[event.pk])
        response = self.client.get(rules)
        self.assertContains(response, details)
        self.assertContains(response, "Shared competition capacity: 50 players")
        self.assertNotIn("capacity", response.context["form"].fields)
        self.assertContains(self.client.get(sessions), rules)
        self.assertContains(self.client.get(review), sessions)
        response = self.client.post(details, {
            "name": event.name, "kind": event.kind, "facility": event.facility_id, "start_date": event.start_date,
            "end_date": event.end_date, "entry_type": "teams", "capacity": 12,
        })
        self.assertRedirects(response, rules)
        division.refresh_from_db()
        self.assertEqual(division.capacity, 12)
        self.assertContains(self.client.get(rules), "Shared competition capacity: 12 teams")

    def test_same_day_registration_requires_an_explicit_cutoff(self):
        now = timezone.make_aware(datetime.combine(self.date, time(8)))
        division = self.division("scramble", status="open")
        event = division.competition
        with patch("django.utils.timezone.now", return_value=now):
            self.assertFalse(event.registration_is_open)
            with self.assertRaisesMessage(ValidationError, "Registration is closed"):
                registration.register(self.people[0], division, True)

            url = reverse("reopen_registration", args=[event.pk])
            self.client.force_login(self.outsider)
            self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_login(self.staff)
            bad = {"cutoff": f"{self.date}T09:14", "reason": "Same-day signups"}
            self.assertContains(self.client.post(url, bad), "15-minute boundary")
            self.assertEqual(self.client.post(url, {
                "cutoff_0": str(self.date), "cutoff_1": "09:15", "reason": "Same-day signups",
            }).status_code, 302)
            event.refresh_from_db()
            self.assertTrue(event.registration_is_open)
            registration.register(self.people[0], division, True)
        with patch("django.utils.timezone.now", return_value=now + timedelta(hours=1, minutes=15)):
            self.assertFalse(event.registration_is_open)

    def test_manual_roster_entry_on_a_closed_competition(self):
        division = self.division(status="closed", fee=Decimal("40"))
        self.client.force_login(self.staff)
        response = self.client.post(reverse("manual_roster", args=[division.pk]), {
            "first": self.people[0].username, "second": self.people[1].username,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(division.teams.get().members.count(), 2)
        registration_row = division.registrations.get(player=self.people[0])
        self.assertTrue(registration_row.director_added)
        self.assertIsNone(registration_row.acknowledged_at)
        self.assertEqual(division.competition.status, "closed")
        with self.assertRaisesMessage(ValidationError, "Acknowledge"):
            checkout(registration_row, self.people[0], "http://localhost/ok", "http://localhost/cancel")

    def test_registration_window_and_thirty_minute_default(self):
        from MainApp.forms import SessionForm

        event = self.event()
        opening, cutoff = event.default_registration_window(now=timezone.make_aware(
            datetime.combine(self.date - timedelta(days=14), time(8))))
        self.assertEqual(timezone.localtime(opening).date(), self.date - timedelta(days=7))
        self.assertEqual(timezone.localtime(cutoff).time(), time.min)
        inside_week = opening + timedelta(days=2, hours=3)
        self.assertEqual(event.default_registration_window(now=inside_week)[0], inside_week)
        division = Division.objects.create(competition=event, skill="intermediate", kind="mixed", format="rr")
        self.assertEqual(division.match_minutes, 30)
        session = self.session(division)
        from MainApp.services.scheduling import candidate_slots
        start, end, _, _ = next(candidate_slots(session))
        self.assertEqual(end - start, timedelta(minutes=30))
        form = SessionForm(division=division)
        clock_options = form.fields["starts_at"].widget.widgets[1].choices
        self.assertEqual([entry[0] for entry in clock_options][1:6], ["00:00", "00:15", "00:30", "00:45", "01:00"])

    def test_public_bracket_and_role_specific_scores(self):
        division = self.division("single", count=2)
        self.session(division)
        version = self.publish(division)
        match = version.matches.filter(outcome="scheduled").get()
        url = reverse("bracket", args=[version.pk])
        score_url = reverse("submit_score", args=[match.pk])
        official_url = reverse("official_score", args=[match.pk])
        self.assertNotContains(self.client.get(url), score_url)
        self.client.force_login(self.outsider)
        self.assertNotContains(self.client.get(url), score_url)
        self.assertEqual(self.client.post(score_url, {"a": 11, "b": 7}).status_code, 403)
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(url), official_url)
        entrant = match.participants.filter(side=1).first().actual_player
        self.client.force_login(entrant)
        self.assertContains(self.client.get(url), score_url)
        self.assertNotContains(self.client.get(url), official_url)
        self.assertEqual(self.client.post(score_url, {"a": 11, "b": 7}).status_code, 302)
        opponent = match.participants.filter(side=2).first().actual_player
        self.client.force_login(opponent)
        self.assertContains(self.client.get(url), "Confirm or dispute")

    def test_director_can_reopen_one_division_without_reopening_others(self):
        event = self.event(status="scheduled")
        first = self.division("scramble", event=event)
        second = self.division("scramble", event=event, skill="advanced")
        cutoff = timezone.localtime(timezone.now()) + timedelta(days=1)
        cutoff = cutoff.replace(minute=0, second=0, microsecond=0)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(reverse("reopen_division_registration", args=[event.pk, first.pk]), {
            "cutoff_0": cutoff.date().isoformat(), "cutoff_1": cutoff.strftime("%H:%M"), "reason": "One more player",
        }).status_code, 302)
        first.refresh_from_db()
        self.assertTrue(first.registration_is_open)
        self.assertFalse(second.registration_is_open)
        registration.register(self.people[0], first, True)
        with self.assertRaises(ValidationError):
            registration.register(self.people[1], second, True)
        self.client.post(reverse("end_division_registration_override", args=[event.pk, first.pk]))
        first.refresh_from_db()
        self.assertFalse(first.registration_is_open)

    def test_session_names_clock_labels_and_game_targets(self):
        from MainApp.forms import SessionForm

        division = self.division(count=4)
        session = self.session(division, offset=7)
        form = SessionForm(data={
            "starts_at_0": str(self.date), "starts_at_1": "13:00",
            "ends_at_0": str(self.date), "ends_at_1": "16:00",
            "courts": [court.pk for court in self.courts],
        }, division=division, instance=Session(division=division))
        self.assertTrue(form.is_valid(), form.errors)
        first = form.save()
        self.assertIn("1:00 PM", first.name)
        self.assertNotIn("round_limit", form.fields)
        clock = dict(form.fields["starts_at"].widget.widgets[1].choices)
        self.assertEqual(clock["00:00"], "12:00 AM")
        self.assertEqual(clock["13:00"], "1:00 PM")
        default = scheduling.generate(division, self.staff)
        self.assertEqual(default.matches.filter(session=first).count(), 6)
        self.assertEqual(default.matches.filter(session=session).count(), 6)
        session.game_target = 1
        session.save()
        override = scheduling.generate(division, self.staff)
        self.assertEqual(override.matches.filter(session=first).count(), 6)
        self.assertEqual(override.matches.filter(session=session).count(), 2)
        self.assertEqual(scheduling.feasibility(division, 4)[0]["target"], 3)

    def test_schedule_and_payment_downloads_are_permission_scoped(self):
        division = self.division(count=2)
        self.session(division)
        version = self.publish(division)
        schedule_url = reverse("schedule_csv", args=[version.pk])
        payment_url = reverse("director_payments") + "?export=csv"
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(schedule_url).status_code, 403)
        self.assertEqual(self.client.get(payment_url).status_code, 403)
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(schedule_url), "9:00 AM")
        self.assertContains(self.client.get(payment_url), "Competition,Division,Player")
