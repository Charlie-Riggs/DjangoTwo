from MainApp.models import Division, Match


def standings(version, ranking=None, stage=None, keys=None, session_id=None):
    division = version.division
    individual = division.kind == Division.Kind.SCRAMBLE
    entries = division.registrations.select_related("player") if individual else division.teams.all()
    if keys is None:
        if individual:
            keys = version.matches.values_list("participants__registration_id", flat=True)
        else:
            keys = set(version.matches.values_list("team_a_id", flat=True))
            keys.update(version.matches.values_list("team_b_id", flat=True))
    entries = entries.filter(pk__in=keys)
    table = {
        entry.pk: dict(key=entry.pk, name=str(entry), wins=0, losses=0, scored=0, allowed=0, forfeits=0)
        for entry in entries
    }
    matches = version.matches.filter(outcome__in=[Match.Outcome.COMPLETE, Match.Outcome.FORFEIT, Match.Outcome.DOUBLE_FORFEIT])
    if stage:
        matches = matches.filter(stage=stage)
    if session_id:
        matches = matches.filter(session_id=session_id)
    for match in matches.prefetch_related("participants"):
        for side in (1, 2):
            ids = [player.registration_id for player in match.participants.all() if player.side == side] if individual else [match.team_a_id if side == 1 else match.team_b_id]
            for key in ids:
                if key not in table:
                    continue
                row = table[key]
                if match.winner == side:
                    row["wins"] += 1
                else:
                    row["losses"] += 1
                    row["forfeits"] += match.outcome != Match.Outcome.COMPLETE
                if match.outcome == Match.Outcome.COMPLETE:
                    scored, allowed = (match.score_a, match.score_b) if side == 1 else (match.score_b, match.score_a)
                    row["scored"] += scored
                    row["allowed"] += allowed
    for row in table.values():
        row["played"] = row["wins"] + row["losses"]
        row["percentage"] = round(100 * row["wins"] / row["played"], 1) if row["played"] else 0
        row["differential"] = row["scored"] - row["allowed"]

    def competitive(row):
        if (ranking or division.ranking) == "points":
            return -row["scored"], -row["differential"]
        return -row["wins"], row["losses"], -row["differential"]

    ordered = sorted(table.values(), key=lambda row: (competitive(row), row["name"].casefold()))
    previous = None
    for index, row in enumerate(ordered, 1):
        key = competitive(row)
        if previous != key:
            rank = index
            previous = key
        row["rank"] = rank
    return ordered
