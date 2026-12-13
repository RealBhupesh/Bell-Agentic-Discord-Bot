# Bell

Bell is a fun, motivating AI friend for Discord. Talk to it in plain words: start a message with
"bell" (or mention it) and say what you want, such as `bell show her pfp`, `bell who is my crush`,
`bell motivate me for my exam` or `bell I'm a girl`. It also moderates, plays music and includes a
tool-using AI agent. Anything that acts on its own is **off by default** and has to be switched on
per server by a moderator.

Ground rules:

- Talking to Bell in natural language only ever runs everyday commands. Moderation and admin
  commands (kick, ban, warn, mute, clear, ...) never run from chat; they need the real `&command`.
- Members can opt out of member-targeted fun features with `&exclude`, and delete their stored
  fun-feature data with `&wipefun`.
- `/crush` reads recent server chat (never DMs). It is on by default, posts a one-time notice the first
  time it is used, anyone can opt out for good with `/nocrush`, and admins can switch it off with
  `&crushguess off`. See [/crush](#crush-who-is-someones-crush).
- The agent can *read* a few things, but any action with consequences (warn, timeout, lock a
  channel, post a message) becomes a Confirm / Cancel card that a moderator has to click.
- Automation (scheduled agent tasks, escalation proposals) is off until a server turns it on.

> **Status: hobby / pre-production.** None of this has been proven in production. The test suite
> covers the logic with fakes; see [What has and hasn't been tested](#what-has-and-hasnt-been-tested).

Further docs:

- [docs/DEMO.md](docs/DEMO.md): a scripted walkthrough for a private test server, using only
  synthetic data.
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): self-hosting, storage options (JSON or Postgres),
  owner-only decisions, logs.
- [docs/TESTING.md](docs/TESTING.md): the offline suite, the PostgreSQL integration tests and CI.
- [.env.example](.env.example): every supported environment variable, with a comment and a safe
  default.

## Talk to Bell in plain words

Start a message with `bell` (or @mention Bell). Bell works out what you mean:

| You say | Bell does |
| --- | --- |
| `bell show her pfp` / `bell show his photo` (as a reply) | shows the replied-to person's avatar |
| `bell show riya's avatar` / `bell show @riya pfp` | shows that member's avatar (names are matched fuzzily) |
| `bell my avatar` / `bell show your pfp` | your avatar / Bell's own avatar |
| `bell who is my crush` / `bell crush her` / `bell who does @aman like` | runs `/crush` for that person |
| `bell I'm a girl` / `bell I am a boy` | sets your gender for `/crush` (same as `/setgender`) |
| `bell motivate me` / `bell motivate me for my exam` / `bell motivate @friend` | a short pep talk |
| `bell who is @aman` | user info |
| `bell server info` | server info |

If Bell can't tell whose avatar you mean, it asks you to reply to their message or mention them.
Any other `bell <command> ...` still runs that command, unless it is a moderation or admin command.
The parser is `bell_intents.py` (pure, unit-tested in `tests/test_bell_intents.py`).

## Motivation

`/motivate [@member] [about]` (or `bell motivate me ...`) sends a short, upbeat pep talk, optionally
about something ("for my exam tomorrow"). It uses the AI when it can and falls back to a built-in
line when the AI is unavailable or over budget. If the text reads as distress, Bell skips the pep talk
and gently points to someone you trust or a helpline.

## Bell's voice (fun, warm, motivating)

Bell's chat replies (mention chat and `&ai` / `&ask`) are friendly, witty and encouraging by default.
Servers that want the old savage Bell can turn roast mode on. Summaries, moderation and Psych Support
keep their neutral prompts.

```
&roastlevel [off|light|roast]   show or set Bell's voice in this server (Manage Server to set; default light)
&noroast                        opt out: Bell is plain with you and won't joke about you to others
&roastme                        opt back in
```

Servers that already chose a level keep it; only the default changed (from `roast` to `light`).

Limits, enforced in code and not only in the prompt (`bell_persona.py`):
- No slurs, threats, "kys"-style lines, jabs about protected traits, appearance, health or family. A reply that trips the filter is retried once at `light`, then replaced with a short canned line; it is never sent.
- A message that reads as distress (self-harm talk) gets a plain, kind reply at every level.
- Opting out also covers being mentioned: if someone mentions an opted-out member, Bell is told not to joke about them.
- Bell never roasts unprompted; it only replies when addressed.

## 🧹 Message Wipe — remove one person's history, fast

Someone joins your server and starts reading through a member's old chats. That member may have thousands of messages, far too many to delete by hand, and getting themselves banned shouldn't be the only way out. **Message Wipe** finds every message one person sent across the server and deletes it in one go. Filters let you pick exactly which messages go.

```
&wipe <@user | user_id> [amount | all] [filters…]      (also /wipe with a user picker)
&wipeme [amount | all] [filters…]                       (members wipe their own messages, if enabled)
&wipestop        &selfwipe <on|off|status>        &wipehelp
```

**How it works**
1. Bell scans the channels you choose and shows live progress, with a **Stop** button.
2. You get a **preview**: how many messages matched, which channels they're in, the date range, and an estimated time.
3. Nothing is deleted until you press **Delete**. Messages under 14 days old are bulk-deleted 100 at a time; older ones are deleted one by one in the background.
4. A summary goes to the mod-log. **Message contents are never logged.**

**Filters** (combine freely)

| What | Syntax |
|---|---|
| Channels (default: all) | `#general #memes`, `in:general,memes`, `here`, `archived` (include archived threads) |
| Skip channels | `-#rules`, `exclude:announcements` |
| Message type (any of) | `text` `links` `invites` `attachments`/`files` `images` `videos` `audio` `embeds` `stickers` `mentions` `replies` `emoji` |
| Exclude a type | `-images`, `no:links` |
| Words | `contains:"my address"` (repeat = any of), `except:"keep this"`, `regex:pattern` |
| Time | `newer:7d`, `older:30d` (`s m h d w mo y`), `after:2025-01-01`, `before:2025-06-30` |
| Length | `minlen:5`, `maxlen:200` |
| Other | `pinned` (pinned messages are kept unless you add this), `preview` (count only), `scan:5000` (max messages read per channel) |

**Examples**
```
&wipe @someone all                                   # everything they ever sent
&wipe @someone 500 #general images links             # their newest 500 images/links in #general
&wipe 123456789012345678 all older:30d -#announcements   # works even after they left the server
&wipeme all contains:"my number" preview             # see how many of your messages mention it
```

**Safety:** `&wipe` needs *Manage Messages*, and it only scans channels where both you and Bell have that permission. You can't wipe someone whose top role is equal to or higher than yours, or the server owner. Only one wipe runs per server at a time. `&wipeme` is **off by default**; a server manager turns it on with `&selfwipe on`, and each member can use it once every 10 minutes.

## Feature tour

The default prefix is `&` (`BOT_PREFIX`). `&help` lists the commands. Many fun and AI commands are
hybrid commands, so they also work as `/slash` commands once slash commands have synced.

### Moderation

- Manual tools: `&kick`, `&ban`, `&unban`, `&mute` / `&unmute` (Discord timeouts), `&warn`,
  `&warnings`, `&clearwarns`, `&lock` / `&unlock`, `&slowmode`, `&clear <n>`,
  `&bulkdelete <#channel> <n>`, `&pb` / `&pba` (remove bot and webhook messages).
- AutoMod (`&automod on|off|status`): a blocked-word list (`data/bad_words.txt`, reload with
  `&reloadbadwords`), link blocking, and spam detection with an automatic timeout. Off unless
  `AUTOMOD_ENABLED=true` or a moderator turns it on.
- AI moderation guard (`&aiguard`, `&aimodmode`): optional AI-assisted case review with a shadow
  period. Off by default (`AI_MOD_ENABLED=false`).
- Mod log: `&setmodlog [#channel]` / `&clearmodlog`. Manual actions, AutoMod actions and every
  confirmed agent action are logged there.

### Fun and AI

- Optional welcome concierge DM for new members, with channel suggestions.
- AI conversation helpers: `&ai` / `&ask`, `&aisummary`, `&catchup`, `&serverinsights`, plus fun
  commands such as `&roast`, `&vibe`, `&futureme`, `&rizzcoach`, `&argument` and `&debate`.
  Member-targeted ones refuse to analyse anyone who used `&exclude`.
- Music: `&join`, `&play <link or search>`, `&queue`, `&skip`, and so on. Needs `ffmpeg`. Spotify
  links need `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET`.

The economy ("Business Empire"), XP / levels / streaks / quests and the Crush-o-Meter dice game were
removed. Their old data files are left on disk untouched.

### /crush: who is someone's crush?

`/crush [@member]` (yourself if you leave it out), or just `bell who is her crush`, reads recent server
chat, works out who that member really talks with, and names their likely crush with a **crush score**
out of 100. Groq `openai/gpt-oss-120b` (high reasoning) writes the playful read. The reply is an embed
with a meter and score for the top three people, a 💞 mutual / 👀 one-sided label for each, the read,
vibe tags and the crush.

How it decides (all counted locally in `crush_guess.py`; the model only writes the playful part and
can only pick someone from the local top three):

- **Bonds, not volume.** Replies weigh 3, mentions 1, back-and-forth turns 1, plus a bonus for quick
  replies (within 90 s). Two-way bonds rank above one-sided ones, so whoever spams the most doesn't win.
- **Recent counts more.** Each interaction is weighted with a two-week half-life.
- **Deep scan.** Bell reads the `CRUSH_MAX_CHANNELS` (default 20) most recently active channels and
  threads, up to `CRUSH_SCAN_PER_CHANNEL` (default 1000) messages each.
- **Opposite gender first.** If Bell knows both people's gender, same-gender people are left out of the
  ranking. Gender comes from what members tell Bell (`/setgender male|female|clear` or
  `bell I'm a girl`) or else from the server's gender roles. It is never guessed from chat text. People
  whose gender is unknown are still ranked; if nobody of the opposite gender is left, Bell ranks
  everyone and says so.
- **Crush score** = 55% bond strength + 30% how mutual it is + 15% the model's confidence, shown as 1-99.
  It always names someone when there is enough chat.

Controls and limits:

- On by default. The first use in a server posts a one-time notice in that channel.
  `&crushguess off` (Manage Server) turns it off, `&crushguess on [#channel]` turns it back on, and
  `&crushguess status` shows the state and opt-out count.
- `/nocrush` opts a member out for good: their messages are never read, counted or named, and they
  can't run `/crush` either. `/crushme` undoes it.
- Chat history lives in memory for one request and is never written to disk or logs. The model sees
  pseudonyms ("Member A") and cleaned text with no links, emails, phone numbers or ids; names are
  put back only in the reply. Only opt-outs, on/off flags and self-set genders are saved
  (`data/crush_guess_state.json`).
- 10 minute cooldown per member and `CRUSH_DAILY_CAP` runs per server per day. A run that finds too
  little chat gives the daily slot back. The same member's result is reused for 30 minutes (in memory),
  so re-running doesn't re-roll or spend budget; opting out clears those cached results.

**Discord policy risk, in plain words.** The Discord Developer Policy says not to use API data to "profile Discord users, their identities, or their relationships with other users", and also restricts mining message content and using it for AI training. `/crush` profiles who a user talks to and guesses at their relationships, so it falls squarely under that rule. Discord can take action against the bot or its application, including removal. The bot owner knows this and chose to ship it anyway. Message Content intent review (if the bot is verified) is the most likely place this gets noticed. Groq's terms also apply to what is sent to them. Because `/crush` is now on by default, it reaches every server the bot is in; to lower the risk, run `&crushguess off` in servers you don't control.

### Agent tools (`&agent`)

`&agent <request>` runs a plan-act-check loop (`agent_core.py`) over a tool registry
(`agent_tools.py`) built from existing bot functions. It replies only in the channel where it was
invoked, and its output is screened with the blocked-word list and the AI-guard heuristics before
posting.

- Read-only tools run straight away: `member_info`, `channel_info`, `warn_count` and `modlog_tail`
  (these two are moderator-only), `xp_lookup`, `economy_lookup`, and `search_messages` (the bot's
  in-memory message buffers, limited to channels the requester can read).
- Consequential tools never run directly: `warn`, `timeout`, `lock_channel`, `unlock_channel`,
  `post_message` and `schedule_followup` each become a Confirm / Cancel card. Only a member who passes
  the bot's moderator check (plus the tool's own Discord permission, for example Moderate Members for
  `timeout`) can confirm. The requester or any moderator can cancel. Cards expire after 10 minutes.
  Every confirmed execution, and every failure, is written to the mod log.
- Limits: at most 5 tool calls per request, 60 seconds overall, and `AGENT_DAILY_CAP` requests per
  user per UTC day (default 20).

### Agentic automation (all default-OFF)

`agentic_automation.py` lets the bot run agent work on its own, inside hard limits. **Nothing runs
until a server enables it** with `&agentic` (Manage Server permission). Settings live in the
server's `agentic` block of the guild settings; with no block, nothing runs. `&agentic status` shows
what is on and today's usage.

- **Scheduled agent tasks** (`&agentic scheduled on`, then
  `&agentic task add <name> | <schedule> | #channel | <prompt>` and `&agentic task enable <name>`):
  5-field cron in UTC, or `@hourly` / `@daily` / `@weekly` / `@monthly`. New tasks start
  **disabled**. Runs use the same agent loop and tool registry as `&agent`, so consequential tools
  only ever produce Confirm cards; a scheduled run never executes them. Each task has its own daily
  model-call cap (default 10, `&agentic task cap <name> <n>`). Governor feature: `agent_scheduled`.
- **Escalation proposals** (`&agentic escalation on [threshold] [#mod-channel]`): when AutoMod
  records `threshold` violations (default 3) by one member within 24 hours, the agent reads that
  member's warnings and recent AutoMod cases (read-only) and posts **one** proposal card (timeout,
  ban or watch) to the mod channel. At most one proposal per member per 24 hours. Confirm only
  records the decision in the mod log; **nothing is applied automatically**. Governor feature:
  `agent_escalation`.
- **Engagement nudges** (`&agentic nudges on [#channel] [server daily cap]`): templated streak and
  open-quest reminders (no model call), only for members who opted in with `&nudges on`. At most one
  nudge per member per day and `server daily cap` per server per day (default 10). Each nudge must
  also be admitted by the governor's `engagement_nudge` daily cap.

Separate from `&agentic`, two older proactive features also exist and are off unless enabled:
auto engagement loops (`AUTO_LOOPS_ENABLED`, code default `false`) and proactive thread revival
(`THREADREVIVE_PROACTIVE_ENABLED`, code default `false`).

## Architecture

```
                 Discord gateway
                        │
                        ▼
 ┌───────────────────────────────────────────────────────────────┐
 │ bot.py  (discord.py commands, events, background task loops)  │
 │  moderation · engagement · economy · music · fun · AI helpers │
 └──┬──────────────┬──────────────────┬───────────────┬──────────┘
    │              │                  │               │
    ▼              ▼                  ▼               ▼
 agent_core.py  agentic_automation.py  crush_game.py   request_groq_completion
 (plan-act-     (scheduler, escalation, (consent game)          │
  check loop)    nudges)                                        ▼
    │              │                                    groq_budget.py
    ▼              │                                    (budget governor:
 agent_tools.py ◄──┘                                     RPM/RPD/TPM/TPD,
 (tool registry,                                         feature caps,
  pending actions)                                       model fallback,
                                                         fail closed)
                        all persistent state                    │
                                 │                              │
                                 ▼                              ▼
                     storage.py (storage adapter) ◄─────────────┘
                     ├─ JsonFileBackend  (default: data/*.json)
                     └─ PostgresBackend  (only if DATABASE_URL is set)
```

- **`bot.py`**: the Discord bot itself. Reads configuration from the environment (via
  `python-dotenv`), registers commands and events, and wires the modules below together. It is a
  large single file.
- **`agent_core.py`**: the `&agent` loop. Asks the model for one JSON decision at a time (call a
  tool or give the final reply) and enforces the tool-call, time and daily limits.
- **`agent_tools.py`**: the tool registry. Read-only tools run immediately; consequential tools
  return a pending action that bot.py turns into a Confirm / Cancel card.
- **`agentic_automation.py`**: scheduled tasks, escalation proposals and nudges. Does not import
  discord; bot.py injects the Discord callbacks.
- **`crush_game.py`**: the Crush-o-Meter game. Also discord-free.
- **`groq_budget.py`**: the Groq budget governor. Every Groq chat completion goes through it.
- **`storage.py`**: the storage adapter. Every piece of durable state is one JSON document under a
  short key (`guild_settings`, `warnings`, `economy`, `crush_game`, `groq_budget`, ...). The default
  `JsonFileBackend` keeps one file per key under `data/` with atomic writes and a `.bak` mirror. The
  optional `PostgresBackend` is used only when `DATABASE_URL` is set. See
  [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the full layout and migration steps.
- **`db/`**: `schema.sql` for the Postgres backend and `migrate_json_to_postgres.py` for copying
  existing JSON state into it.

## Quickstart

### 1. Requirements

- Python **3.10 or newer** (command signatures use `X | None` syntax, which discord.py evaluates
  at runtime). The test suite was last run on Python 3.13; older versions have not been checked.
- `ffmpeg` on the host, only if you want music.
- A Discord application and bot token.
- Optional: a Groq API key (recommended AI provider, protected by the budget governor) or an
  OpenRouter key.

### 2. Install

```bash
python -m venv .venv
```

```bash
source .venv/bin/activate
```

```bash
pip install -r requirements.txt
```

`asyncpg` is in `requirements.txt` but is only imported when `DATABASE_URL` is set.

### 3. Create the bot in the Discord Developer Portal

1. Go to <https://discord.com/developers/applications> and click **New Application**.
2. Open **Bot**, then **Reset Token**, and copy the token. It goes in `.env` as
   `DISCORD_BOT_TOKEN`. Never commit it.
3. On the same page, under **Privileged Gateway Intents**, enable **Message Content Intent** and
   **Server Members Intent**. (Presence Intent is only needed if you set
   `DISCORD_ENABLE_PRESENCE_INTENT=true`.)
4. Open **OAuth2 → URL Generator**. Select the scopes `bot` and `applications.commands`. Under bot
   permissions, pick what you will use: View Channels, Send Messages, Embed Links, Read Message
   History, Manage Messages, Moderate Members, Kick Members, Ban Members, Manage Channels, and Connect
   and Speak for music.
5. Open the generated URL and invite the bot to a **private test server** first.

### 4. Configure `.env`

```bash
cp .env.example .env
```

Set at least `DISCORD_BOT_TOKEN`. For AI features set `AI_PROVIDER=groq` and `GROQ_API_KEY`.
Everything else has a safe default; [.env.example](.env.example) explains each variable.

### 5. Run

```bash
python bot.py
```

In your test server, type `&help`. Logs go to standard output (see
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#5-logs-and-what-to-watch)).

## Running the tests

```bash
pip install -r requirements-dev.txt
```

```bash
python -m pytest -q
```

The suite needs no Discord token, network access or database. The Postgres backend is exercised
against an in-process fake (`tests/fakes.py`), and state fixtures under `tests/fixtures/` are
synthetic. Integration tests against a real PostgreSQL server
(`tests/test_storage_postgres_integration.py`) are skipped unless `BELL_TEST_DATABASE_URL` is set;
see [docs/TESTING.md](docs/TESTING.md) for running them locally with Docker and for CI.

You can also preview a Postgres migration against the synthetic fixtures without a database:

```bash
python db/migrate_json_to_postgres.py --dry-run --data-dir tests/fixtures/json_state
```

## Budget safety

Bell is set up so that, by default, it cannot spend money or exceed a free AI tier on its own.

### The governor

Every Groq chat completion goes through `GroqBudgetGovernor` in `groq_budget.py`:

- **Per-model token buckets** for requests/minute, requests/day, tokens/minute and tokens/day
  (`GROQ_LIMIT_RPM`, `GROQ_LIMIT_RPD`, `GROQ_LIMIT_TPM`, `GROQ_LIMIT_TPD`; per-model overrides with
  `GROQ_MODEL_LIMITS=model=rpm:rpd:tpm:tpd;...`).
- **FIFO queue**: a short wait for a minute budget (up to `GROQ_BUDGET_MAX_WAIT_SECONDS`) is spent in
  line, and the queue is bounded (`GROQ_QUEUE_MAX`).
- **Model fallback**: on HTTP 429 or an exhausted budget, the next model in the chain is tried.
- **Circuit breaker**: once every model is out of budget, AI commands reply "AI budget used up for
  today" without calling Groq.

The governor applies to **Groq only**. If you choose OpenRouter (`AI_PROVIDER=openrouter`), requests
are limited by the bot's in-flight limit and circuit breaker, but not by the governor's per-day
budgets or feature caps. The per-feature caps that do not involve a model call (the crush game,
engagement nudges) are enforced by the governor regardless of provider.

### Free-tier model defaults

The default chain is `openai/gpt-oss-120b`, then `openai/gpt-oss-20b`, then `qwen/qwen3.8-27b`. The
default limits are 30 requests/min, 1,000 requests/day, 8,000 tokens/min and 200,000 tokens/day per
model.

These numbers come from **Groq's public rate-limit documentation** for the free tier. They have
**not** been verified against the owner's own Groq key or account, and Groq can change them. Check
your limits in the Groq console and lower the `GROQ_LIMIT_*` values if yours are stricter.

Models that Groq serves only on paid tiers (`llama-3.3-70b-versatile`, `llama-3.1-8b-instant`,
`moonshotai/kimi-k2-*`) are dropped from every model chain, including ones you set in the
environment, unless you set `GROQ_ALLOW_ENTERPRISE_MODELS=1`.

### Fail-closed persistence (`QuotaPersistenceError`)

Usage counters are saved through the storage adapter after every change and loaded at start, so a
restart does not reset daily allowances. If the counters cannot be trusted, the governor refuses
work instead of guessing:

- If saving the counters fails, or a stored counter file exists but is unreadable or corrupt, new AI
  requests (and capped non-AI features) are refused with
  "AI is paused: the bot could not safely record its usage limits. Please tell the bot owner."
  Internally this is `QuotaPersistenceError`.
- A *missing* counter file (fresh install) is normal and starts with full budgets.
- Requests resume once a save succeeds again, or once the owner restores a good counter file or
  deletes the broken one (deleting it means accepting fresh counters).
- The governor never overwrites unreadable stored counters with fresh, lower ones.

With the default JSON backend, one bot process per counter file is assumed. Counters are only safe to
share between several processes with the Postgres backend, which updates them under an advisory lock.

### Per-feature caps

Each AI-using feature has a `policy_key` that the governor can cap per UTC day:

| Feature | Cap variable | Default |
| --- | --- | --- |
| `&agent` (per user, enforced in `agent_core.py`) | `AGENT_DAILY_CAP` | 20 per user |
| Crush-o-Meter plays | `CRUSH_GAME_DAILY_CAP` | 50 |
| Crush-o-Meter AI joke line | `CRUSH_GAME_FLAVOR_DAILY_CAP` | 50 |
| Scheduled agent tasks (all) | `AGENTIC_SCHEDULED_DAILY_CAP` | 50 |
| Escalation proposals | `AGENTIC_ESCALATION_DAILY_CAP` | 50 |
| Engagement nudges | `AGENTIC_NUDGE_DAILY_CAP` | 100 |
| Anything else | `GROQ_FEATURE_DAILY_CAPS=name=n,...` | unlimited (`GROQ_FEATURE_DAILY_CAP_DEFAULT=0`) |

`GROQ_FEATURE_DAILY_CAPS` overrides the per-feature defaults above. Each scheduled task also has its
own per-task cap (default 10), and nudges have a per-server daily cap (default 10).

## What has and hasn't been tested

- The unit tests (`python -m pytest`) cover the governor, storage adapter, migration dry run, agent
  loop and tools, agentic automation and the crush game, all with fakes and synthetic fixtures.
- The Postgres backend is tested against fakes and, in CI, against a throwaway PostgreSQL 16
  container (`tests/test_storage_postgres_integration.py`: adapter contract, concurrent locked
  updates from two connection pools, the Groq governor and the migration script). **It has never
  been run against a live hosted Postgres database or with the bot connected to Discord.** Treat it
  as experimental. Known JSON/Postgres differences are listed in
  [docs/TESTING.md](docs/TESTING.md#known-differences-between-the-json-and-postgresql-backends).
- The Groq free-tier limits used as defaults come from Groq's public docs and have not been tested
  against the owner's key.
- Nothing in this repository should be described as production-proven.

## Presence (agentic phase 1): Bell joins chats on its own

Off everywhere by default. An admin (Manage Server) turns it on per channel: `&presence on [#channel]`, `&presence off [#channel]`, `&presence status`. Members can opt out with `/nopresence` (`/presenceme` undoes it).

- Bell reads the last few messages (kept in memory only, never stored) and a small Groq call decides whether it has something worth adding. Most of the time it stays silent.
- Limits (env overridable): 30% chance per eligible message, 45 s between model checks per channel, 4 min cooldown, 5 replies per hour per channel, 40 per day per server, and quiet until 4 human messages pass after Bell speaks.
- Skips: bots, opted-out members, short or link-only messages, sensitive topics (grief, health, abuse, self-harm), and anything that looks like a person-to-person exchange (mentions, replies to someone else, quick ping-pong).
- Persona: uses Bell's voice but unprompted replies are capped at the `light` level (`PRESENCE_MAX_LEVEL`) so Bell does not roast people who did not talk to it. Hard limits and the reply filter still apply; a reply that fails them is dropped, not sent.
- Replies are sent as a reply with no mentions. Only the channel allowlist and opt-outs are saved (`data/presence_state.json`).
- Uses the existing Groq budget governor (`feature="presence"`). Needs the Message Content intent, which this bot already uses.

## More agentic features (phase 2)

- **Memory, consent only.** `/remember <fact>`, `/whatdoyouknow` (only you see it), `/forget <n>`, `/forgetme`. Max 15 notes of 160 characters per person per server. Links, mentions, emails, long numbers and password-like text are rejected. Bell never reads chat to build notes. Your notes are only used when you talk to Bell or Bell replies to you in Presence, and never shown to others. Stored in `data/bell_memory.json`.
- **Birthdays.** `/birthday set 14 mar`, `/birthday clear`, `/birthday list`. An admin sets the channel with `&birthdaychannel set [#channel]` (`off` disables). Bell wishes once per year using fixed templates (no model call). Feb 29 is celebrated on Feb 28 in non-leap years. Day rollover uses `BIRTHDAY_UTC_OFFSET_MINUTES` (default 330). Stored in `data/bell_birthdays.json`.
- **`/verdict [topic]`** rules on the recent argument; **`/recap`** (alias `/tldr`) summarises the last messages. Only on request, one use per channel per minute, skips opted-out members, strips links and mentions, and passes the persona safety filter. Uses the Groq budget governor.
