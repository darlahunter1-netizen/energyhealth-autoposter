"""The command line: one verb per thing that can happen.

    preflight check every key for real: telegram, buffer, instagram, media
    watch    sit on the channel and pick up every new post, automatically
    doctor   print why posts are or are not arriving, from the API itself
    import   take material from an update dump or a Desktop export
    plan     decide what goes out and when (writes queue.json)
    build    render every planned post into media/<date>/
    publish  hand the built media to Buffer (dry run unless told otherwise)
    check    verify media and the queue without touching the network

Every command is safe to run twice. That is not a nicety: the daily job runs on
a schedule, and a rerun after a failure is the normal case, not the exception.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import intake, planner, telegram
from .config import Config, ConfigError

ROOT = Path(__file__).resolve().parents[1]


def _config(args) -> Config:
    """Settings from the real environment.

    `from_env({})` would have read an empty dict and every setting would have
    looked missing - in a workflow that reads like "the secret is not set".
    Passing None is what makes it read os.environ.
    """
    return Config.from_env(None, workdir=Path(args.workdir) if args.workdir else None)


def _state(config: Config) -> tuple[dict, Path]:
    path = config.paths()["state"]
    return planner.load_state(path), path


def cmd_watch(config: Config, args) -> int:
    """The unattended path: new posts in the channel become material here.

    Everything lives in `.health-state.json`, which the daily workflow commits
    back to the repo - that is the memory between two runs, and the reason a
    post is never picked up twice.
    """
    config.require_telegram_token()
    state, path = _state(config)
    report = intake.poll(config, state,
                         rounds=args.rounds, timeout=args.timeout,
                         save=lambda st: planner.save_state(path, st))
    planner.save_state(path, state)
    print(f"intake: {report.summary()}")
    for line in report.skipped:
        print(f"  skipped: {line}")
    for line in report.errors:
        print(f"  error: {line}")
    queued = len(intake.tg_state(state)["pending"])
    print(f"queue: {queued} post(s) waiting to be built")
    # A network blip while asking Telegram for updates is not a failed run.
    # The old behaviour - exit 1 on any error - killed the whole tick before
    # the day was planned or built, so a single "Connection reset by peer"
    # silently cost the account a day of posts. Whatever is already in the
    # queue can still be built and published, so the error is reported and the
    # run continues; the next tick asks again.
    if report.errors:
        print(f"  (continuing: {len(report.errors)} error(s) left for the next tick)")
    return 0


def cmd_preflight(config: Config, args) -> int:
    """Every key, checked by calling the service, not by reading a variable."""
    from . import preflight

    checks, ready = preflight.run(config)
    for check in checks:
        print(check.line())
    print()
    if ready:
        print("READY: everything a real publish needs answers.")
        return 0
    print("NOT READY: fix the [FAIL] lines above. Everything else is fine.")
    return 1


def cmd_doctor(config: Config, args) -> int:
    config.require_telegram_token()
    state, _ = _state(config)
    for line in intake.diagnose(config, state):
        print(line)
    return 0


def cmd_import(config: Config, args) -> int:
    """Fetch new posts from the channel into content/inbox/<id>/."""
    token = args.bot_token or ""
    if not token and not args.mtproto:
        raise ConfigError("import needs --bot-token (or --mtproto with a session)")
    inbox = config.paths()["inbox"]
    updates = json.loads(Path(args.updates).read_text(encoding="utf-8")) if args.updates else []
    posts = [p for p in (telegram.parse_update(u, config.telegram_channel) for u in updates) if p]
    if not posts:
        print("no channel posts in that update file")
        return 0
    for post in posts:
        folder = inbox / str(post.message_id)
        folder.mkdir(parents=True, exist_ok=True)
        if post.text:
            (folder / "text.txt").write_text(post.text, encoding="utf-8")
        if post.video:
            try:
                telegram.download_file(token, post.video, folder / "raw.mp4")
                print(f"  {post.message_id}: video saved")
            except telegram.TelegramError as exc:
                print(f"  {post.message_id}: {exc}")
        elif post.kind == "text":
            print(f"  {post.message_id}: text saved")
    return 0


def cmd_plan(config: Config, args) -> int:
    """Turn the queue into dated slots.

    The queue is `.health-state.json`, not a folder listing: a post that arrived
    from the bot and was downloaded lives in the same place as one imported
    from an export, and `used` is the single list that decides what has already
    been published. A folder scan would plan the same testimonial again on the
    next run, because the folder never goes away.
    """
    state, state_path = _state(config)
    intake.queue_from_inbox(config, state)
    # The reserve is asked for *before* the "is there anything" check, not
    # after it: with an empty queue that check returns "the channel has been
    # quiet" and exits, and the Drive folder was never consulted. That is how
    # a quiet channel stayed quiet while thirteen testimonials sat in the
    # owner's own folder.
    posts = intake.posts_from_state(state)
    if (not posts or not _has_usable_video(config, state)) and \
            getattr(config, "drive_folder", ""):
        try:
            from . import drive as drive_module
            taken = drive_module.sync(config, state, limit=1)
            if taken.get("taken"):
                print(f"drive: {drive_module.summary(taken)}")
        except Exception as exc:           # noqa: BLE001 - never block a day
            print(f"drive: could not take a clip ({exc})")
        posts = intake.posts_from_state(state)
    if not posts:
        # Nothing to plan means nothing to publish: a queue or slot list left
        # from the last productive day would be re-sent under today's date.
        for name in ("slots.json", "queue.json"):
            (config.paths()["content"] / name).unlink(missing_ok=True)
        # Distinguishing "nothing new" from "nothing ever" matters: a scheduled
        # run that finds the channel quiet must not be a red X in Actions, and
        # an operator looking at an empty account deserves to know why.
        quiet = bool((state.get("used") or [])) or bool(intake.tg_state(state)["seen"])
        if quiet:
            print("nothing new since the last run: the channel has been quiet, "
                  "and everything already received has been published")
            return 0
        print("the channel has produced nothing yet. A bot receives new posts "
              "only while it is being polled, so this is normal on a fresh "
              "install - publish a post in the channel and the next run takes it.")
        return 0
    try:
        from . import publish as publish_module

        start_day = args.start
        wanted = [(__import__("datetime").date.fromisoformat(start_day)
                   + __import__("datetime").timedelta(days=n)).isoformat()
                  for n in range(max(1, args.days))]
        taken = publish_module.roles_taken(config, wanted)
        if any(taken.values()):
            print("already in Buffer: " + ", ".join(
                f"{day} {sorted(roles)}" for day, roles in taken.items() if roles))
        # Buffer's plan holds ten scheduled posts per channel and refuses the
        # eleventh. Counting first means a full plan stops the tick instead of
        # rendering a Reel that cannot be scheduled - the render also marks the
        # testimonial used, so a refusal used to cost the material as well.
        free = publish_module.free_slots(config)
        if args.days and free <= 0:
            print(f"buffer is full: {publish_module.SCHEDULED_LIMIT} scheduled "
                  "posts are already in the plan; nothing is built until one "
                  "publishes. The material is kept for tomorrow.")
            return 0
        slots = planner.plan(posts, state, config, days=args.days,
                             start=args.start, taken=taken, limit=free)
    except planner.PlanError as exc:
        # Being out of material is a fact about the channel, not a fault in the
        # code: one testimonial feeds one day. The run says so and stops green.
        # Yesterday's files go too: a stale queue must never be handed to
        # Buffer under today's date, and a stale slot list would render it.
        for name in ("slots.json", "queue.json"):
            (config.paths()["content"] / name).unlink(missing_ok=True)
        print(f"nothing to plan today: {exc}")
        return 0
    slots = _add_topic_if_no_carousel(config, state, slots)
    # `planned` is a claim on a source for the day, and it is what stops a
    # second run from planning the same clip twice. A claim that is never
    # released is worse than no claim at all: a failed build left the post
    # invisible to every later run, and the account went quiet with material
    # sitting in the queue. `build` releases it when the render fails.
    state["planned"] = [slot.source_id for slot in slots]
    planner.save_state(state_path, state)
    out = config.paths()["content"] / "slots.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps([slot.as_dict() for slot in slots],
                              ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for slot in slots:
        print(f"  {slot.date} {slot.time} {slot.role:9} <- message {slot.source_id}")
    print(f"{len(slots)} slots written to {out.relative_to(config.workdir)}")
    return 0


def _add_topic_if_no_carousel(config: Config, state: dict, slots: list) -> list:
    """The evening post does not go missing when the channel has no text.

    A testimonial channel posts video; text comes in bursts and then stops for
    weeks. A day is a Reel at noon and a carousel at seven, so without this the
    account fell silent every evening the channel had nothing to say. The
    topics file is written by the owner and used only when the channel itself
    gave nothing - the channel always wins when it speaks.
    """
    from . import drive as drive_module

    if not slots or any(slot.role == "carousel" for slot in slots):
        return slots
    path = config.workdir / drive_module.TOPICS_FILE
    topic = drive_module.take_topic(path, state)
    if topic is None:
        return slots
    message_id = drive_module.id_for("topic:" + str(topic.get("id") or topic["title"]))
    entry = {"message_id": message_id, "date": "0",
             "text": drive_module.topic_text(topic), "file_id": "",
             "local_video": False, "duration": 0.0, "thread_id": 0,
             "attempts": 0, "last_error": ""}
    tg = intake.tg_state(state)
    tg["pending"] = [item for item in tg["pending"]
                     if item["message_id"] != message_id] + [entry]
    drive_module.mark_topic(state, topic, len(drive_module.topics(path)))
    day = slots[0].date
    from .planner import Slot

    slots = slots + [Slot(day, config.carousel_slot, "carousel", message_id,
                          title=topic["title"])]
    print(f"  evening: the channel had no text, so the carousel comes from "
          f"topics.json ({topic.get('id')})")
    return slots


def cmd_build(config: Config, args) -> int:
    from . import build

    slots_path = config.paths()["content"] / "slots.json"
    if not slots_path.exists():
        print("nothing to build: no slots for today")
        return 0
    state, state_path = _state(config)
    if not args.no_drain:
        report = intake.drain(config, state)
        print(f"media: {report.downloaded} video(s) on disk")
        for line in report.errors:
            print(f"  error: {line}")
        planner.save_state(state_path, state)
    slots = [planner.Slot.from_dict(item)
             for item in json.loads(slots_path.read_text(encoding="utf-8"))]
    by_date: dict[str, list[planner.Slot]] = {}
    for slot in slots:
        by_date.setdefault(slot.date, []).append(slot)
    failed = 0
    built = []
    for date, day_slots in by_date.items():
        print(f"{date}")
        for item in build.build_day(config, day_slots, model=args.model):
            built.append(item)
            status = "ok" if not item.errors else "FAILED"
            if item.errors:
                failed += 1
            print(f"  {item.role:9} {status} {len(item.media)} file(s) "
                  f"{('; '.join(item.errors))[:80]}")

    # design.md asked for a queue the next step can read without re-deriving
    # anything; without this line `build` succeeded and `publish` said
    # "no queue.json", which is exactly the kind of gap that only shows up when
    # the two commands run in the same job.
    queue = build.to_queue(config, built)
    queue_path = config.paths()["content"] / "queue.json"
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")

    # A post only counts as used once its media exists. Doing it here - not at
    # plan time - is what makes a failed render retry tomorrow instead of
    # silently skipping the testimonial.
    # A source is used only when *every* slot built from it has media. Three
    # slots of one testimonial are one video: if the Reel rendered and a Story
    # failed, the source is still spent - but if nothing rendered, marking it
    # used would throw the material away while nothing was published. That is
    # exactly what happened to a post the bot could not download.
    rendered = {item.source_id for item in built if not item.errors and item.media}
    failed_ids = {item.source_id for item in built if item.errors}
    done = sorted(rendered - failed_ids)
    if done:
        intake.mark_used(state, done)
    # Whatever failed goes back to being available. Without this a clip whose
    # render failed once was claimed for ever and never retried.
    if failed_ids and state.get("planned"):
        state["planned"] = [] if failed_ids >= set(state["planned"]) else [
            source for source in state["planned"] if source not in failed_ids]
    if done or failed_ids:
        planner.save_state(state_path, state)
    print(f"{len(queue)} queued in content/queue.json, {len(done)} source(s) marked used")
    return 1 if failed and not args.allow_partial else 0


def cmd_publish(config: Config, args) -> int:
    """Upload what exists, then either stop or hand it to Buffer.

    Two separate decisions on purpose:

    * `--upload` puts the rendered files on the public media branch. That is
      reversible and is what a "can the account see this file" test needs.
    * `--confirm PUBLISH` is the only thing that creates posts, and it checks
      the channel's real queue first, so a rerun cannot duplicate a slot.
    """
    from . import media, publish

    queue_path = config.paths()["content"] / "queue.json"
    if not queue_path.exists():
        # Nothing was built today, which is the normal state of a channel that
        # has been quiet. A scheduled run must report that as a fact, not as a
        # red X every morning - an alarm that is always on is not an alarm.
        print("nothing to publish: no post was built for today. "
              "The channel has produced no new material since the last run.")
        return 0
    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    live = args.confirm == "PUBLISH"

    repo = None
    if args.upload or live:
        repo = media.Repo.from_env()

    uploaded = 0
    created = 0
    failed = 0
    for entry in queue:
        if entry.get("error"):
            print(f"  skip {entry['role']} {entry['date']}: {entry['error']}")
            continue
        role = entry["role"]
        # Optimistic default is wrong here: an entry that raises before Buffer
        # answers was never published, and the cleanup below has to see that.
        entry["created"] = False
        local = [Path(config.workdir) / item for item in entry["media"]]

        urls: dict[str, str] = {}
        if repo is not None:
            try:
                urls = media.publish_files(
                    repo, local, config.workdir,
                    commit_note=f"{role} {entry['date']} {entry['source_id']}")
                uploaded += len(urls)
            except media.MediaError as exc:
                failed += 1
                print(f"  {entry['date']} {entry['time']} {role:9} upload FAILED: {exc}")
                continue
        else:
            print(f"  {entry['date']} {entry['time']} {role:9} "
                  f"not uploaded (pass --upload)")
            continue

        assets = []
        alts = entry.get("alt") or []
        for index, path in enumerate(local):
            url = urls.get(str(path)) or urls.get(str(path.resolve())) or ""
            if path.suffix == ".mp4":
                assets.append(publish.video(url))
            else:
                alt = alts[index] if index < len(alts) else ""
                assets.append(publish.image(url, alt=alt))
        payload = publish.build_payload(config.channel_id, entry["caption"],
                                        entry["due_at"], role, assets)
        if args.save_payload:
            out = config.paths()["content"] / "payloads" / f"{role}-{entry['source_id']}.json"
            publish.write_plan([payload], out)
        try:
            note = publish.send(config, payload, dry_run=not live)
        except publish.PostError as exc:
            failed += 1
            entry["refused"] = str(exc)
            print(f"  {entry['date']} {entry['time']} {role:9} FAILED: {exc}")
            continue
        if note.startswith("created"):
            created += 1
            entry["created"] = True           # persisted with the queue file
        else:
            entry["created"] = False
        print(f"  {entry['date']} {entry['time']} {role:9} {note}")

    queue_path.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")
    print(f"\n{uploaded} file(s) uploaded, {created} post(s) created, {failed} failure(s)")
    if not live:
        print("nothing was sent: pass --confirm PUBLISH to publish for real")
        return 1 if failed else 0

    # A day only stops being pending once Buffer has actually taken every slot.
    # `build` marks a source used the moment its files exist, which is right -
    # a failed render must not be retried forever - but a slot that Buffer
    # refused would otherwise be forgotten: the queue file is committed and the
    # next run would start from an empty one, and tomorrow's plan would have
    # nothing left to build from. Keeping the file makes the retry automatic.
    if failed:
        print("the day stays in the queue; the next run will try the same slots "
              "again instead of losing them")
        full_plan = all("limit reached" in str(entry.get("refused", "")).lower()
                        for entry in queue if not entry.get("created"))
        if full_plan:
            # Nothing is wrong with the day: the plan is simply full, which is
            # the normal state of a healthy account three days out. Exiting
            # non-zero here painted every tick red for a fact about the plan.
            print("buffer's plan is full; the day waits for a slot to free up")
            return 0
        # `build` claims a source the moment its files exist, which is right
        # for a failed render - it must not be retried forever. It is wrong for
        # a post Buffer refused: the clip was never published, and holding it
        # "used" burns a testimonial the account still needs. A full plan
        # (ten scheduled posts) refused a whole day this way.
        from . import intake as intake_module

        state, state_path = _state(config)
        alive = {entry["source_id"] for entry in queue
                 if not entry.get("error") and entry.get("created", True)}
        refused = {entry["source_id"] for entry in queue
                   if entry.get("error") or not entry.get("created", True)}
        for source in sorted(refused - alive):
            if source in (state.get("used") or []):
                state["used"] = [item for item in state["used"] if item != source]
                print(f"  source {source} goes back to the pool: buffer did not take it")
        if state.get("planned"):
            state["planned"] = [item for item in state["planned"]
                                if item not in refused]
        planner.save_state(state_path, state)
    else:
        queue_path.unlink(missing_ok=True)
        print("queue cleared: every slot is in Buffer's hands")
    return 1 if failed else 0


def cmd_drive(config: Config, args) -> int:
    """Pull the owner's Drive folder into the queue. Exit 0 if anything came."""
    from . import drive as drive_module
    from . import intake

    state, path = _state(config)
    report = drive_module.sync(config, state, limit=getattr(args, "limit", 1))
    planner.save_state(path, state)
    print(drive_module.summary(report))
    return 1 if report["errors"] else 0


def _has_usable_video(config: Config, state: dict) -> bool:
    """Is there a video in the queue that can actually be rendered?

    A post whose file the Bot API refused for size is not usable: it has no
    bytes on disk, so a Reel built from it fails. Asking this before planning
    is what decides whether the Drive reserve is needed.
    """
    from . import intake

    return any(post.kind == "video" and not post.blocked
               for post in intake.posts_from_state(state))

def cmd_due(config: Config, args) -> int:
    """Is there anything for this run to do? Exit 0 = yes, 1 = no.

    The outside clock knocks every five minutes. Most knocks land on a channel
    that has been quiet and a day that is already built, and those must cost a
    couple of API calls, not ten minutes of rendering. One getUpdates with a
    zero timeout answers "did anything arrive" without acknowledging or
    downloading anything, so asking is harmless.
    """
    queue_path = config.paths()["content"] / "queue.json"
    if queue_path.exists():
        try:
            if json.loads(queue_path.read_text(encoding="utf-8")):
                print("due: a built day is waiting to be published")
                return 0
        except (json.JSONDecodeError, OSError):
            pass
    state, _ = _state(config)
    tg = intake.tg_state(state)
    if tg["pending"]:
        print(f"due: {len(tg['pending'])} post(s) waiting to be built")
        return 0
    # A Drive folder is material too, and it must be noticed by the cheap gate
    # rather than discovered after the expensive steps have been skipped.
    if getattr(config, "drive_folder", ""):
        try:
            from . import drive as drive_module

            files = drive_module.list_files(config.drive_folder)
            fresh = [f for f in files if not intake.is_known(state, drive_module.id_for(f.file_id))]
            if fresh:
                print(f"due: {len(fresh)} file(s) waiting in the Drive folder")
                return 0
        except Exception as exc:
            print(f"drive: cannot list the folder ({exc})")
    if not config.telegram_token:
        print("not due: no telegram token to ask with")
        return 1
    try:
        updates = telegram._call(config.telegram_token, "getUpdates",
                                 {"offset": tg["offset"], "timeout": 0,
                                  "limit": 1,
                                  "allowed_updates": ["message", "channel_post"]},
                                 timeout=20)
    except telegram.TelegramError as exc:
        # If the question cannot be asked, assume there is work: a missed post
        # costs a day, a wasted run costs a minute.
        print(f"due: cannot ask the channel ({exc}) - running to be safe")
        return 0
    if updates:
        print("due: the channel has a new post")
        return 0
    print("not due: nothing new in the channel, nothing waiting to publish")
    return 1


def cmd_check(config: Config, args) -> int:
    """Every built file opens and is the size its format promises."""
    from . import build

    media_root = config.paths()["media"]
    if not media_root.exists():
        print("no media yet")
        return 1
    problems = 0
    for path in sorted(media_root.rglob("*")):
        if path.suffix.lower() not in (".mp4", ".jpg", ".png"):
            continue
        if path.stat().st_size < 8_000:
            print(f"  too small: {path}")
            problems += 1
            continue
        if path.suffix.lower() == ".mp4":
            try:
                duration, width, height = build.reel.probe(path)
                if width != 1080 or height != 1920:
                    print(f"  wrong size: {path} {width}x{height}")
                    problems += 1
                elif duration < 3:
                    print(f"  too short: {path} {duration:.1f}s")
                    problems += 1
            except build.reel.ReelError as exc:
                print(f"  unreadable: {path} {exc}")
                problems += 1
    print(f"{problems} problem(s)")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="health", description=__doc__)
    parser.add_argument("--workdir", default="",
                        help="defaults to HEALTH_WORKDIR, then the current folder")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("drive", help="pull the owner's Drive folder into the queue")
    p.add_argument("--limit", type=int, default=1,
                   help="how many new clips to fetch (one is enough for a day)")
    p.set_defaults(func=cmd_drive)

    p = sub.add_parser("watch", help="poll the channel and queue every new post")
    p.add_argument("--rounds", type=int, default=1,
                   help="long-poll cycles; 12 x 25s covers about five minutes")
    p.add_argument("--timeout", type=int, default=25)
    p.set_defaults(func=cmd_watch)

    sub.add_parser("doctor", help="say why posts are or are not arriving").set_defaults(
        func=cmd_doctor)

    sub.add_parser("preflight",
                   help="verify telegram, buffer, instagram and the media branch").set_defaults(
        func=cmd_preflight)

    p = sub.add_parser("import"); p.add_argument("--bot-token", default="")
    p.add_argument("--updates", default="", help="a Bot API getUpdates json dump")
    p.add_argument("--mtproto", action="store_true")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("plan")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--start", required=True, help="first date, YYYY-MM-DD")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("build"); p.add_argument("--model", default="small")
    p.add_argument("--no-drain", action="store_true",
                   help="do not fetch missing videos before rendering")
    p.add_argument("--allow-partial", action="store_true",
                   help="exit 0 even when one slot failed to render")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("publish")
    p.add_argument("--confirm", default="", help="the literal word PUBLISH to post for real")
    p.add_argument("--upload", action="store_true",
                   help="put the files on the public media branch even without posting")
    p.add_argument("--save-payload", action="store_true",
                   help="also write each Buffer payload next to the queue")
    p.set_defaults(func=cmd_publish)

    sub.add_parser("due",
                   help="cheap: is there anything to do right now?").set_defaults(
        func=cmd_due)

    p = sub.add_parser("check"); p.set_defaults(func=cmd_check)

    args = parser.parse_args(argv)
    config = _config(args)
    try:
        return args.func(config, args)
    except ConfigError as exc:
        print(f"configuration: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
