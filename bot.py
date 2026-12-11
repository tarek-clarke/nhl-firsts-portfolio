"""Backfill NHL goal history, draft a verified post, and publish a reserved draft."""

import argparse
import json
import logging
import os
import re
import sys
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import events
from history import CAP_ERA_START, DAY, DataError, connect, final_games, find_stats, load_promotions, request_json, sync, verify_boxscore

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger(__name__)
DEFAULT_MODEL = "gemini-3.1-flash-lite"
EASTERN = ZoneInfo("America/Toronto")
POST_SPACING = timedelta(minutes=20)
TARGET_SECRETS = {
    "x": ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"),
    "bluesky": ("BLUESKY_HANDLE", "BLUESKY_APP_PASSWORD"),
}


def write_post(stat):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise DataError("GEMINI_API_KEY is required to write the post")
    model = os.getenv("GEMINI_MODEL") or DEFAULT_MODEL
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", model):
        raise DataError("Invalid GEMINI_MODEL")
    payload = {
        "contents": [{"parts": [{"text": (
            "Use only the verified NHL statistic as the social post. "
            "Copy the sentence exactly into the text field without any introduction, "
            "commentary, URLs, or hashtags.\n"
            f"Verified sentence: {stat.fact}"
        )}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT", "properties": {"text": {"type": "STRING"}},
                "required": ["text"],
            },
        },
    }
    response = request_json(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        payload=payload, headers={"x-goog-api-key": key},
    )
    candidates = response.get("candidates") or []
    if candidates:
        parts = candidates[0].get("content", {}).get("parts", [])
        raw = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        try:
            text = json.loads(raw)["text"].strip()
        except (ValueError, KeyError, TypeError, AttributeError):
            text = ""
        if text == stat.fact and len(text.encode("utf-8")) <= 280:
            return text
    # Gemini may decline or return unsupported copy. The exact verified sentence is publishable.
    LOG.warning("Using the verified sentence because Gemini did not return approved wording.")
    return stat.fact


def eligible_targets(db, stat, targets, now):
    cutoff = (now - POST_SPACING).isoformat()
    blocked = {row[0] for row in db.execute("""
        SELECT target FROM deliveries
        WHERE (game_date = ? AND game_id IN (0, ?)) OR reserved_at > ?
    """, (str(stat.end), stat.game_id, cutoff))}
    return [target for target in targets if target not in blocked]


def reserve(db, stat, text, targets, token, boxscore_source=None):
    now = datetime.now(timezone.utc)
    with db:
        db.execute("BEGIN IMMEDIATE")
        targets = eligible_targets(db, stat, targets, now)
        db.executemany(
            "INSERT INTO deliveries (game_date, target, game_id, run_token, text, evidence, reserved_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(str(stat.end), target, stat.game_id, token, text, json.dumps(stat.evidence(boxscore_source)), now.isoformat())
             for target in targets],
        )


def post_x(text):
    import tweepy

    client = tweepy.Client(
        consumer_key=os.environ["X_API_KEY"],
        consumer_secret=os.environ["X_API_SECRET"],
        access_token=os.environ["X_ACCESS_TOKEN"],
        access_token_secret=os.environ["X_ACCESS_TOKEN_SECRET"],
        wait_on_rate_limit=False,
    )
    # Tweepy's request path delegates to Session.request without setting a timeout.
    request = client.session.request

    def request_with_timeout(*args, **kwargs):
        return request(*args, **(kwargs | {"timeout": 30}))

    client.session.request = request_with_timeout
    response = client.create_tweet(text=text, user_auth=True)
    return str(response.data["id"])


def post_bluesky(text):
    api = "https://bsky.social/xrpc"
    session = request_json(
        f"{api}/com.atproto.server.createSession",
        payload={"identifier": os.environ["BLUESKY_HANDLE"],
                 "password": os.environ["BLUESKY_APP_PASSWORD"]},
    )
    response = request_json(
        f"{api}/com.atproto.repo.createRecord",
        headers={"Authorization": f"Bearer {session['accessJwt']}"},
        payload={
            "repo": session["did"], "collection": "app.bsky.feed.post",
            "record": {"$type": "app.bsky.feed.post", "text": text,
                       "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")},
        },
    )
    return response["uri"]


def publish(db, token):
    senders = {"x": post_x, "bluesky": post_bluesky}
    drafts = db.execute(
        "SELECT * FROM deliveries WHERE run_token = ? AND status = 'reserved' ORDER BY target", (token,)
    ).fetchall()
    errors = []
    for draft in drafts:
        identity = (draft["game_date"], draft["target"], draft["game_id"], token)
        condition = "WHERE game_date = ? AND target = ? AND game_id = ? AND run_token = ?"
        with db:
            update = db.execute("UPDATE deliveries SET status = 'sending' " + condition +
                                " AND status = 'reserved'", identity)
        if not update.rowcount:
            continue
        try:
            remote_id = senders[draft["target"]](draft["text"])
        except Exception as error:
            # A timeout can happen after acceptance. Keep the reservation and never resend it.
            with db:
                db.execute("UPDATE deliveries SET status = 'uncertain' " + condition, identity)
            LOG.error("%s request failed (%s). Check that account for a post before intervening.",
                      draft["target"], type(error).__name__)
            errors.append(draft["target"])
            continue
        with db:
            db.execute("UPDATE deliveries SET status = 'published', remote_id = ? " + condition,
                       (remote_id, *identity))
        LOG.info("Published to %s (%s).", draft["target"], remote_id)
    if errors:
        raise DataError(f"Unconfirmed publication to {', '.join(errors)}")
    if not drafts:
        LOG.info("No new post reserved for this run.")


def ready_slate(now):
    """Keep checking the same NHL date after midnight until the morning fallback."""
    day = now.date() - DAY if now.hour < 12 else now.date()
    games = final_games(day)
    if games is None:
        LOG.info("NHL games for %s are still in progress or scheduled.", day)
    elif not games:
        LOG.info("No regular-season games for %s.", day)
    else:
        LOG.info("All %s regular-season games for %s are final.", len(games), day)
        return day
    return None


def main():
    now = datetime.now(EASTERN)
    today = now.date()
    yesterday = today - DAY
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "history.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("slate", help="Print the NHL game date once the nightly slate is final.")
    ingest = commands.add_parser("sync", help="Backfill missing dates, optionally through today's finished games.")
    event_ingest = commands.add_parser("sync-events", help="Collect event totals for one verified slate.")
    event_ingest.add_argument("--end", type=date.fromisoformat, default=yesterday)
    event_ingest.add_argument("--catch-up", action="store_true", help="Retry up to three missing event dates.")
    draft = commands.add_parser("draft", help="Find a verified first. Defaults to preview mode.")
    send = commands.add_parser("publish", help="Send only the posts reserved under this run token.")
    for command in (ingest, draft):
        command.add_argument("--start", type=date.fromisoformat,
                             default=os.getenv("HISTORY_START") or str(CAP_ERA_START))
        command.add_argument("--end", type=date.fromisoformat, default=yesterday)
    ingest.add_argument("--max-days", type=int, default=45)
    ingest.add_argument("--workers", type=int, default=4)
    draft.add_argument("--promotions", type=Path, default=ROOT / "data" / "bobblehead_nights.csv")
    draft.add_argument("--all", action="store_true", help="Preview one verified first per qualifying game.")
    draft.add_argument("--check-boxscore", action="store_true", help="Cross-check the scorer with the live NHL box score.")
    draft.add_argument("--targets", default="", help="Comma-separated subset of x,bluesky.")
    draft.add_argument("--run-token", help="Unique run identifier required when reserving posts.")
    send.add_argument("--run-token", required=True)
    args = parser.parse_args()

    if args.command == "slate":
        day = ready_slate(now)
        if day is not None:
            print(day)
        return
    if args.command in {"sync", "draft"} and not args.start <= args.end <= today:
        parser.error("Use an ordered date range ending today or earlier in Eastern time.")
    if args.command == "sync" and (args.max_days < 1 or not 1 <= args.workers <= 8):
        parser.error("Use at least one sync day and between one and eight workers.")

    with closing(connect(args.db)) as db:
        if args.command == "sync":
            sync(db, args.start, args.end, args.max_days, args.workers, require_end_games=args.end == today)
        elif args.command == "sync-events":
            if args.end > today:
                parser.error("Event sync requires a completed NHL slate.")
            events.prepare(db)
            if args.catch_up:
                for day in events.missing_event_dates(db, CAP_ERA_START, args.end)[:3]:
                    try:
                        events.sync_event_date(db, day)
                    except DataError as error:
                        LOG.warning("Event totals still unavailable for %s: %s", day, error)
            else:
                events.sync_event_date(db, args.end)
        elif args.command == "publish":
            publish(db, args.run_token)
        else:
            targets = list(dict.fromkeys(item.strip() for item in args.targets.split(",") if item.strip()))
            if any(target not in TARGET_SECRETS for target in targets):
                parser.error("Publication targets are x and bluesky.")
            if targets and args.all:
                parser.error("--all previews drafts only. Publication selects one first per check.")
            if targets and (not args.run_token or args.end not in {yesterday, today}):
                parser.error("Publication requires a run token and today's or yesterday's completed games.")
            load_promotions(db, args.promotions)
            events.prepare(db)
            event_stats = events.find_event_stats(db, args.start, args.end)
            goal_stats = find_stats(db, args.start, args.end)
            ranked = [stat for stat in event_stats if stat.priority <= 4] + goal_stats + [
                stat for stat in event_stats if stat.priority > 4
            ]
            selected = set()
            candidates = []
            for stat in ranked:
                if stat.game_id not in selected:
                    candidates.append(stat)
                    selected.add(stat.game_id)
            if not candidates:
                LOG.info("No verified first for %s.", args.end)
                return
            if targets:
                missing = [name for target in targets for name in TARGET_SECRETS[target] if not os.getenv(name)]
                if missing:
                    raise DataError(f"Configure these publishing secrets: {', '.join(missing)}")
            for stat in candidates:
                pending_targets = eligible_targets(db, stat, targets, datetime.now(timezone.utc))
                if targets and not pending_targets:
                    continue
                boxscore_source = None
                if targets or args.check_boxscore:
                    boxscore_source = (events.verify_event_stat(stat) if isinstance(stat, events.EventStat)
                                       else verify_boxscore(db, stat))
                text = write_post(stat) if targets or (not args.all and os.getenv("GEMINI_API_KEY")) else stat.fact
                print(text)
                print(json.dumps(stat.evidence(boxscore_source), indent=2))
                if targets:
                    reserve(db, stat, text, pending_targets, args.run_token, boxscore_source)
                if not args.all:
                    break
            else:
                if targets:
                    LOG.info("No unposted first is eligible at this check.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        main()
    except (DataError, OSError, ValueError) as error:
        LOG.error("%s", error)
        sys.exit(1)
    except (KeyError, TypeError) as error:
        LOG.error("Unexpected API or input format (%s).", type(error).__name__)
        sys.exit(1)
