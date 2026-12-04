# Waco Regional Pickleball

Waco Regional Pickleball is a server-rendered Django application for running leagues and tournaments. Directors configure competitions and courts. Players register, pay individually when required, and report results. Spectators can follow published schedules, court assignments, tournament brackets, and standings without an account.

## Run locally

Python 3.13 was used for local verification. Start in the project directory.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py setup_roles
python manage.py createsuperuser
python manage.py runserver
```

Open <http://127.0.0.1:8000/>. In VS Code, select the `.venv` interpreter and use the **Waco Regional Pickleball (Django)** launch configuration. Local development uses SQLite and Central time. The first migration setup creates Waco Regional and Courts 1–8. Sign in with the superuser account you created.

## Run a competition

1. Open the director workspace and create a draft. Select any combination of Beginner, Intermediate, and Advanced when adding divisions. Each level has its own settings, registrations, and schedule. All levels share the competition capacity. Choose a team limit for doubles, a player limit for scramble, or a total-player limit when offering both.
2. Add dated sessions, choose facility courts, and set an optional game target for each session. Single round robin defaults to one game against each other eligible team per session. Double and repeated round robin use their configured repeats. The bracket determines elimination game counts. Games default to 30 minutes, with a 15-minute option. Scheduling time pickers use quarter-hour increments. The preview can estimate weekly capacity and show hypothetical round robin, scramble, or pool matchups before a roster exists.
3. Review and publish the competition. Standard registration opens seven days before the start date, or immediately if published during that week, and closes at midnight at the start of the event date. Use **Reopen registration** with an explicit cutoff for same-day or later exceptions, either for the entire competition or a single division. Directors can manually add existing player accounts by division even while registration is closed. If access is private, generate a join code and copy it when shown, or authorize a player account directly.
4. Review registrations, partner invitations and unmatched players, and payment status. Use the team seed form before generating an elimination draw. The default draw uses team seeds and a nonzero scheduling seed shuffles the draw.
5. Generate a draft schedule. Use coordinated generation when multiple divisions share courts. Review court utilization, matchups, and byes before publishing. Manage future changes through the published schedule preview.
6. Resolve disputed scores, absences, substitutions, and forfeits. Complete the competition after its remaining matches are resolved. Use **Duplicate** to carry configuration and relative session dates into a fresh draft.

### Competition rules

- One division per player per competition. Both doubles partners must finish their own registration and satisfy their own payment obligation before their team is schedule-eligible. A player may register without a partner. Mixed doubles requires one player with each of the Man and Woman profile selections.
- Registration fees are per player and nonrefundable by default. Withdrawal, absence, forfeits, substitutions, and cancellation do not issue refunds. Staff with separate refund permission can explicitly confirm full or partial exceptions with a reason.
- Games are played to 11, win by 2. A player-entered result becomes official after an opposing actual participant confirms it. A director can resolve disputes and correct official results, with an audit record.
- A forfeit awards a win and loss with zero points. A double forfeit awards both sides a loss with zero points. A canceled match contributes no statistics. An elimination match with a double forfeit holds dependent bracket slots until a director records an advancement ruling.
- Approved substitutes take the place of the original player for actual participation and score permissions. Scramble standings award the points and win or loss to the original registration. Fixed doubles standings credit the permanent team.
- Directors choose the official ranking. Wins and losses sorts by most wins, fewest losses, then point differential. Total points sorts by points scored, then point differential. Exact ties share a rank. Consequential pool qualification ties require a recorded ruling.
- Elimination brackets use seeded draws and byes. Double elimination reserves a conditional reset final. Pool brackets reserve playoff courts before qualifiers are known. Qualifiers are assigned from official results, with a director ruling for ties that affect placement.
- Competition notifications are in-app. Account recovery uses Django email and prints reset links to the local server console by default.

## Roles and account recovery

Use Django administration to assign groups created by `setup_roles`. **Competition Creators** can start drafts, **Organization Directors** can manage all competitions, and **Facility Managers** can maintain the court inventory. Add entries under **Competition administrators** for scoped access. **Payment Reviewers** and **Exceptional Refund Managers** also need access to the competition. Django administration requires the account's staff flag.

For recovery without SMTP, an authorized superuser can verify the account holder through the organization's process, then reset the account password through Django administration. Configure SMTP for self-service production recovery.

## Stripe test setup

1. Set `STRIPE_SECRET_KEY` to a Stripe test secret in `.env`.
2. Forward Stripe test events with the Stripe CLI.

   ```sh
   stripe listen --events checkout.session.completed,checkout.session.async_payment_succeeded,refund.created,refund.updated,refund.failed --forward-to localhost:8000/payments/webhook/
   ```

3. Set `STRIPE_WEBHOOK_SECRET` to the signing secret shown by the CLI and restart Django.
4. Sign in as a player with an unpaid registration. Use **Secure checkout** and a Stripe test payment method. The signed webhook confirms payment and updates the dashboard. A late payment that arrives after the available place is lost is flagged for director review.
5. Sign in as a refund manager, open **Payments**, enter a reason and the amount, and explicitly confirm the test refund.

This integration uses hosted Checkout and signed events. Test credentials are required in debug mode. Production live payments require an explicit `STRIPE_ALLOW_LIVE=1` setting and a production webhook endpoint. [Stripe Checkout fulfillment](https://docs.stripe.com/checkout/fulfillment)

## OpenAI assistant setup

Set `OPENAI_API_KEY` and, optionally, `OPENAI_MODEL` in `.env`, then restart Django. Open **AI assistant** from the director workspace.

Try asking it to create a draft four-week intermediate mixed doubles league for 12 teams, charge $40 per player, use four courts, and schedule 5, 6, 6, and 5 games per team. Supply the start date and session windows when requested. Ask for a hypothetical schedule before registration is complete, or a draft schedule once both partners on each team are eligible. For publication, open the server-recorded approval and explicitly confirm it. Approvals are bound to the requester, expire after 30 minutes, and are invalidated by changes to the underlying records. Refunds and permission changes are handled through manual administrative workflows. [OpenAI Responses function calling](https://developers.openai.com/api/docs/guides/function-calling)

## Project layout and verification

| Path | Contents |
| --- | --- |
| `pickleball_project/` | Django settings, URL configuration, and WSGI and ASGI entry points |
| `MainApp/` | Competitions, registration, schedules, brackets, scoring, standings, notifications, and audit records |
| `users/` | Django-backed account flows and player profiles |
| `payments/` | Stripe Checkout, signed webhook handling, individual payment amounts in cents, and exceptional refunds |
| `ai_assistant/` | Responses API tools, chat persistence, and pending action approval |
| `templates/`, `static/` | Bootstrap and Django templates, application styles |
| `DEVELOPMENT_PROGRESS.md` | Implementation checklist and verification status |

```sh
python manage.py makemigrations
python manage.py migrate
python manage.py check
python manage.py test
python manage.py collectstatic --noinput
```

The automated suite uses Django's test database. It includes the 12-team double round robin with weekly targets, the 16-team pool-to-playoff workflow, shared court coordination, scramble partner rotation and substitute credit, and a signed Stripe webhook. External SDK calls used by the suite are mocked or replaced by local payloads.

## Production preparation

Use PostgreSQL for concurrent deployment and apply the migrations to the target database. Use the production settings in `.env.example` with `DJANGO_DEBUG=0`, a strong secret key, allowed hosts, HTTPS, a trusted proxy configuration if applicable, and SMTP. Run `collectstatic` before starting Gunicorn:

```sh
gunicorn pickleball_project.wsgi:application
```

Configure static and media retention and backups. WhiteNoise serves collected static files; configure separate persistent media serving for profile pictures. Review the join-code rate limit before running multiple workers, since the default cache is per process. Run a PostgreSQL concurrency check, a Stripe test-mode checkout and refund, an OpenAI credentialed session, and desktop and mobile browser checks before a production launch.

## Implementation decisions and limits

- Courts are physical facility records. Sessions assign court availability and optional turnover time. Coordinated generation plans divisions in order with shared reservations. Pairing and placement search are bounded and explicitly report a search limit. A search limit can occur for a valid but difficult configuration.
- Hypothetical previews cover round robin, scramble, and pool-stage matchups. Elimination previews require eligible, seeded teams.
- Directors can add or change matchups in partial round robin. Other formats retain their generated matchup and bracket constraints. Future rescheduling preserves locked assignments and all official results. Pool results are locked after playoff qualification to preserve the assigned bracket.
- Paid eligibility uses the captured individual fee at registration. The current base currency is USD. Full refunds remove current paid eligibility while preserving payment and result history.
