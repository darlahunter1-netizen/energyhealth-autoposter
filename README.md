# Energy Health — Instagram for the English audience

Takes the Russian channel [@abouthealthvlg](https://t.me/abouthealthvlg) and
publishes it in English on Instagram: testimonial videos as Reels with English
subtitles, text posts as carousels, plus Stories between them.

Built the same way as the restaurant bot: everything is rendered **ahead of
time**, and the daily job only uploads. A post cannot fail because a model was
slow, because the media already exists on disk.

---

## What it makes

| From the channel | On Instagram | When (Bangkok) |
|---|---|---|
| a testimonial video (Russian speech) | **Reel** 1080×1920, burned-in English subtitles | 12:00 |
| the same video | **3 Stories** — a frame with one translated line | 09:30, 13:00, 18:30 |
| a text post | **carousel**, 5–10 slides, translated | 19:00 |

Slide size is 1080×1350, the tallest Instagram shows in the feed without
cropping. Reels are 1080×1920 and muted: the room sound of a phone recording is
not a soundtrack.

---

## How the translation works, and why it is split in two

Whisper can translate Russian to English in one call. It was the first thing
tried, and it was wrong in a way that matters:

```
RU:  кофе не помогал, спорт казался наказанием
WH:  the coffee didn't help, the fight seemed to be a punishment     ← "спорт" became "fight"
GT:  coffee didn't help, sports seemed like a punishment             ← correct
```

So the pipeline is:

1. **Whisper** (`faster-whisper`, `small`) transcribes Russian *with word
   timings*. That is the part a subtitle cannot fake.
2. **Google Translate** translates the sentence. No API key.
3. Each English word gets a share of its Russian sentence's time, weighted by
   length, so a long word stays up longer than "a".

Every translation is cached in `content/translations.json`. A re-render costs
nothing, and a run without network reproduces last week's output exactly.

**Known limit:** if the English is much longer than the Russian, the words move
faster than a person could say them. Nothing fixes that except shorter
translations, which is why cues are capped at 38 characters / 7 words.

---

## The source is a forum, not a channel

Worth writing down, because it changes the bot's job. `@abouthealthvlg` is a
**supergroup with topics** (`is_forum: true`), not a broadcast channel. Three
consequences, all found by asking the live API:

1. Posts arrive as `message`, not `channel_post`, and each carries a
   `message_thread_id` naming its topic. Both shapes are handled.
2. **Privacy mode matters.** With it on (the default, and this bot has it on),
   a bot in a group receives only messages that address it - not the posts.
   Turn it off in @BotFather: `/setprivacy` → `Disable`. Then remove and re-add
   the bot, because Telegram applies it at join time.
3. **The Bot API cannot read history**, in any mode. It sees new messages after
   the bot joined; what was posted before is invisible to it. `copyMessage` and
   `forwardMessage` of an old id are the check, and they fail.

So the bot covers new posts only. The existing archive needs MTProto.

## How posts come in by themselves

The bot `@publuckbot` ("ботпубликаций") is an **administrator** of
«Энергии Здоровья». That single fact is what makes the whole thing automatic:

> A bot that is an administrator receives **every** message in the group, with
> or without privacy mode. Privacy mode only limits a bot that is a plain
> member. Telegram's own Bot FAQ states it, and `getChatMember` confirms the
> status of this bot every run — `python -m rizhiykot_health.cli doctor` prints
> it in five lines.

So there is nothing to switch on: no `/setprivacy`, no re-adding the bot, no
`api_id`. Verified live, not assumed:

```
bot: @publuckbot (ботпубликаций)
privacy mode: ON - irrelevant here, an administrator bot receives every post
source: Энергии Здоровья (id -1002376914140, supergroup, forum)
bot status in source: administrator
VERDICT: every new post in the source will be picked up automatically.
```

### The loop

```
every 15 min   Actions cron -> cli watch -> getUpdates -> .health-state.json
                          -> video downloaded to content/inbox/<id>/
once a day     Actions cron -> cli plan  -> cli build -> media/<date>/<role>-<id>/
                          -> media branch -> Buffer -> Instagram
```

Four things in that loop are deliberate, each because the obvious version fails:

**The poller runs every 15 minutes, not once a day.** Telegram keeps an
undelivered update for 24 hours. A daily job at 08:15 would silently lose
everything posted at 10:00.

**The update is acknowledged before the video is downloaded.** Telegram
redelivers anything not acknowledged, up to 100 at a time. Acknowledging first,
with the `file_id` already saved, means a run that dies mid-download neither
replays the post nor loses it.

**Media is not committed to the repo.** A testimonial is 10–40 MB; the state
file stores the `file_id` (which stays valid) and the video is fetched again by
the run that actually builds it. Text has no `file_id`, so text is stored
verbatim.

**Nothing is published twice.** `used` lives in `.health-state.json`, which every
run commits back. A source id enters `used` only after its media exists — so a
render that fails is retried tomorrow instead of being skipped.

### Only 20 MB per file through the Bot API

`getFile` refuses anything over 20 MB; that is Telegram's limit, not a setting.
A phone testimonial is usually 10–30 MB, so short clips come through and long
ones do not. When one is too big the run says so once and drops it from the
queue rather than failing every run forever. For those, the export below still
works and has no limit.

### Old posts

An administrator bot reads the **future**, not the archive — `getUpdates`
carries no history. For the posts already in the channel, use the export:

**Telegram Desktop → right-click the chat → Export chat history → format
"Machine-readable JSON", media on**, then

```bash
python -m tools.import_export --export "/path/to/Telegram Desktop/Data"
```

That writes the same `content/inbox/<id>/` layout the bot writes, and
`queue_from_inbox` picks it up into the same queue — so an imported post and a
polled post are the same thing to everything downstream. `api_id` is not needed
for this route, which matters because `my.telegram.org` refuses to issue one
when a VPN is on, when the IP does not match the phone's country, or when the
account is new.

### Translation has four tiers, because one is not enough

| tier | what | why it is here |
|---|---|---|
| glossary.json | the owner's own phrases | slides are bare nouns, and every general engine gets those wrong ("Недосып" → "Shortfall") |
| Google (3 hosts) | best sentences | the default |
| local Marian model | offline, ~300 ms | a runner whose address Google has throttled still ships a post |
| MyMemory | independent service | one service being down is not the same as the account being down |

The order matters and is tested. On a live run Google answered 429 to all three
of its hosts — a shared runner's address gets throttled as a whole — and the
first version of this pipeline failed **every** slot of the day. Today the same
throttled run produces four posts in 21 seconds.

`glossary.json` is checked **before** the translation cache, so editing a line
there changes the next post; a cached translation can never outvote the owner.

## The five things standing between this and a post

`python -m rizhiykot_health.cli preflight` checks each one by calling the
service. The current answer on this machine:

```
[ok]   telegram token: @publuckbot (ботпубликаций)
[ok]   source channel: Энергии Здоровья (id -1002376914140, supergroup, forum)
[ok]   bot rights: administrator - receives every new post
[FAIL] buffer key: AUTH_ERROR "Access token is not valid" - revoked
[FAIL] media branch: GITHUB_REPOSITORY is not set
[ok]   ffmpeg / pillow / faster-whisper
```

1. **A Buffer token that works.** The one supplied answers
   `Access token is not valid`. Buffer → Settings → API → new token →
   repository secret `BUFFER_API_KEY`.
2. **The Instagram account connected in Buffer.** Instagram must be a channel
   of the same Buffer organization. `channels list` prints what is connected;
   preflight fails with the list when nothing is.
3. **`HEALTH_INSTAGRAM_CHANNEL_ID`** — the channel id preflight prints.
4. **`HEALTH_MEDIA_TOKEN`** — a fine-grained token with *Contents: write* on this
   repository, so rendered files reach the `media` branch.
5. **A repository to push to.** The code is committed and ready; it needs a
   remote.

Everything else is done and tested: intake, subtitles, translation with four
tiers, three Stories per video, carousels, Buffer payloads, the media branch.

## Daily flow

Rendered media is keyed `media/<date>/<role>-<source id>/`, so the three
Stories of one day are three separate files. Keying by role alone meant all
three wrote `story/story.jpg` and the queue pointed at the same picture three
times.

| time (Bangkok) | what |
|---|---|
| 09:30 / 13:00 / 18:30 | Stories — three different frames and three different lines |
| 12:00 | Reel — the testimonial, with burned-in English subtitles |
| 19:00 | Carousel — a translated text post, 2–10 slides |

Dry run is the default everywhere. A real publish needs the literal word
`PUBLISH`, or the repository variable `HEALTH_LIVE=true`.

## Settings

| name | where | what |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | secret | the bot that reads the channel |
| `BUFFER_API_KEY` | secret | Buffer's key |
| `BUFFER_ORG_ID` | secret | Buffer organization (optional if the key sees one) |
| `HEALTH_INSTAGRAM_CHANNEL_ID` | secret | the Instagram channel id in Buffer |
| `HEALTH_MEDIA_TOKEN` | secret | Contents: write on this repo, for the media branch |
| `HEALTH_HANDLE` | variable | the handle printed in the footer |
| `HEALTH_LIVE` | variable | `true` turns the scheduled run from dry run into a real publish |

`HEALTH_MEDIA_TOKEN` is needed because Instagram does not accept an upload:
Buffer hands Meta a URL and Meta fetches it. Rendered files therefore go to the
`media` branch of this repo (its own root commit, so the code history never
carries an mp4) and Buffer receives
`https://raw.githubusercontent.com/<owner>/<repo>/media/media/<date>/<post>/<file>`.

## Tests

```bash
python -m pytest tests/ -q      # 32 tests
```

They are written around the things that actually broke:

* a cue too short to read is merged instead of flashing
* a long word gets more screen time than a short one
* text that cannot fit raises instead of shrinking to 6 pt
* a carousel is a `post` — Instagram has no `carousel` type
* a source already used is never planned again
* an edited channel post is ignored, so the same testimonial is not posted twice
* a file over 20 MB says "use MTProto" rather than failing silently
