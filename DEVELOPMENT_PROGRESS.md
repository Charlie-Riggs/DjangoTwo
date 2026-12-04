# Development progress

- [x] Inspect the empty workspace and reconcile the original specification with the final customer policies.
- [x] Initialize Django, authentication, player profiles, project settings, permissions, and the responsive site.
- [x] Implement the creation wizard, competition/division management, private registration, teams, invitations, in-app notifications, and duplication.
- [x] Implement per-session game targets, shared courts, round robin variants, rotating scramble, preview and publication, and future match changes.
- [x] Implement single elimination, double elimination and reset finals, pool play and playoff reservations, and qualification tie rulings.
- [x] Implement score submission and opponent confirmation, forfeits, absences, substitutions, and official point differential standings.
- [x] Implement individual Stripe Checkout, the nonrefundable policy acknowledgment, signed webhook confirmation, and full and partial exceptional refunds.
- [x] Implement authorized Responses API tools and server-side approval for publication and other consequential operations. Financial refunds and permissions stay in their manual workflows.
- [x] Configure the standard eight-court inventory and document account setup.
- [x] Apply schema and data migrations to SQLite, run Django checks, run 35 automated tests, and collect static assets.
- [x] Use shared competition capacity with team and individual entry units, and make saved wizard steps revisitable.
- [x] Exercise production Django settings with a local deploy-check configuration.
- [ ] Run live credentialed Stripe test-mode and OpenAI checks once keys are available.
- [ ] Verify mobile and desktop layouts in a browser and exercise concurrent writes against PostgreSQL before production use.
- [ ] Implement optional registration waitlists.
- [ ] Extend hypothetical previews to elimination brackets without a seeded roster.

- [x] Add quarter-hour time selection, automatic registration windows and scoped exceptions, manual roster entry, and role-specific score actions on published brackets.

- [x] Suggest session names, show AM/PM, use roster-based per-session defaults, and remove the round cap.
- [x] Add schedule filters, print styles, and permission-scoped schedule and payment CSV downloads.
