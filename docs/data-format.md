# Data format

SuperMealPlanner keeps code and household data apart. The app reads one data directory (`SMP_DATA`, default `/data`):

```
household.yaml        people, targets, pills, food rules
settings.yaml         how the app behaves: language, stores, bot, AI provider, reminders (optional)
ingredients.yaml      ingredient catalogue
recipes/*.yaml        one recipe per file
stores/*.yaml         store catalogues: the real product to buy per ingredient (optional)
state/                written by the app: plans/<monday>.yaml, paused.yaml and supermealplanner.db
```

Keep the data directory in its own private repository: it holds health details. Ids are lowercase kebab-case ASCII, and `guests` is not a person id: it names the guest servings. Food names, steps and units are in whatever language you cook in.

## Portion model

Every recipe quantity is for **one reference serving**: what a person eating 2,000 kcal a day puts on the plate. Each person's factor is their calorie target divided by 2,000, so one pot feeds everyone with different plates. The shopping list multiplies by the sum of factors, plus guests.

## household.yaml

```yaml
household: The Example Household
timezone: Europe/Madrid
locale: en                    # fallback language; settings.yaml can override
reference_kcal: 2000
lunch_time: "14:00"
shopping_day: monday
guests: {sunday_lunch: 0}     # extra reference servings: <weekday>_<meal> every week, <YYYY-MM-DD>_<meal> one day
calendar:
  ics_env: CALENDAR_ICS_URL   # env var holding a secret iCal address; optional
  busy_afternoon: ["16:00", "20:00"]   # an event overlapping this window makes the afternoon busy
batch:
  preferred_days: [monday, friday, saturday]   # tried first
  sessions_per_week: 2
  avoid_days: [tuesday]       # never a batch session on these, even when every other afternoon is busy
  start: {saturday: "13:00"}  # optional: when a session cooked the day its lunch is eaten starts, by weekday (10:00 when left out)
people:
  - id: alex
    name: Alex
    sex: male
    birth_year: 1990
    height_cm: 178
    activity_factor: 1.4
    goal: {mode: lose, target_kg: 78, band_kg: [77, 79], max_loss_kg_week: 0.5, waist_cm_max: 89}
    kcal: {start: 2200, floor: 1800, step: 150, every_weeks: 4}
    protein_g: {target: 110, floor: 95}
    fluid_l: [2.5, 3.0]
    weigh_every: week
    glp1: {drug: semaglutide, day: monday, early_week_factor: 0.95, late_week_factor: 1.05}
    packs: [glp1, binge-eating-safe]
    avoid_ingredients: [grapefruit]
    swaps: {milk: oat-drink}    # ingredient id -> the one this person eats instead
    training_days: [monday, thursday]   # strength training: the day's energy target rises
    training_extra_kcal: 150    # by this much; 150 when left out
    meal_factors: {dinner: 0.8} # a smaller (or larger) share of one meal; nothing moves to another
    away: {friday_lunch: out, tuesday_lunch: packed, 2027-01-08_lunch: home}   # meals not eaten at home, see below
    avoid_tags_at_dinner: [cold-soup, fried]
    keep_flags: []              # ingredient flags this person must keep eating: an ingredient swap in a planned meal never takes one out
    pills:                    # shown next to the meal they go with; the app never changes a dose
      waking: []
      breakfast: [{name: Vitamin D3, dose: 2000 IU}]
      lunch: [{name: Omega-3, dose: 1 softgel}]
      dinner: []
      bedtime: [{name: Magnesium, dose: 300 mg, days: [monday, thursday]}]   # days: daily when left out
    notes: ["Drinks more water on hot days"]   # yours, by hand; the chat never changes them
    chat_notes: []              # what the household told the assistant; it adds and removes these
  - id: sam
    name: Sam
    sex: female
    birth_year: 1992
    height_cm: 165
    goal: {mode: maintain, band_kg: [58, 61]}
    kcal: {start: 1800, floor: 1500, step: 100}
    protein_g: {target: 90, floor: 70}
equipment: [oven, air fryer, microwave, induction hob, pressure cooker, steamer basket, hand blender, toaster, pots and pans]   # recipes use only these; optional
rules:                        # per 7 days; the plan validator enforces them
  legumes_min: 4
  fish_min: 3
  oily_fish_min: 2
  salad_daily: true
  max_repeats_per_4_weeks: 2
```

`swaps` changes an ingredient for one person only: their plate and the shopping list use the other ingredient in the same quantity, the recipe text stays as written, and nobody else's plate changes. A `kind: batch` recipe is cooked once, in one pot, for everyone, so no swap applies to it: its plates, its batch sheet and the shopping list all use the recipe's own ingredients (write the recipe with the one the household cooks it with). Swaps apply to the dishes plated per person (breakfasts, snacks, salads). Both ids must be in `ingredients.yaml`, in the same unit, and the one eaten instead must not be among the person's avoided foods. On a day in `training_days` the person's energy target is their calorie target plus `training_extra_kcal` (0 to 600; 150, roughly what 45 to 60 minutes of strength training uses above resting, when left out), so every plate of that day grows a little. `meal_factors` sizes one meal for one person: the meal's plate is the day's portion times that number (0.5 to 1.5; a meal left out is 1), and so is what the shopping list, the batch sheet and the thaw task count for it. The keys are `breakfast`, `lunch`, `side`, `snack` and `dinner`; the snacks to nibble on keep the day's portion. Nothing the meal loses goes to another meal, so the day's plates add up to less than the calorie target, and the target, its weekly adjustment and the protein target stay as they are. `batch.avoid_days` may not hold all seven days. `batch.start` sets, per weekday, the time a session cooked the same day its lunch is eaten starts (`HH:MM`): the Tasks and Cook pages show that time and the batch reminder the evening before says "tomorrow from 13:00" instead of "tomorrow morning". It must come before `lunch_time` (that session cooks that lunch), and the consistency check counts a lunch as eaten at `lunch_time`. Any other session starts at the day's first `batch` reminder (20:00 without one), and one starting at 20:00 or later is said to be at night. A week whose Monday to Wednesday, or Thursday to Sunday, are all avoided gets one session; the morning cook on the first Monday of a new plan, for that day's lunch, is the one exception to the rule.

`guests` adds reference servings for guests at one meal: people on top of the household, never everyone at the table (six at a table of a home of two is 4). Someone of the household who is away is not a guest, nor a negative one: use `away`, below. Each key is an occasion: `<weekday>_<meal>` every week (`saturday_lunch`, `sunday_dinner`), or `<YYYY-MM-DD>_<meal>` on that date only (`2026-12-12_lunch`). On a date with a dated key, that key wins over the weekday key, and a dated 0 cancels the weekly guests that day. A dated key for a past date stays valid and never applies again. The meal is `breakfast`, `lunch`, `snack` or `dinner`. Guests count on the day they eat: the shopping list, the pantry, that day's container on the batch sheet, that day's thaw task and the dish totals in the web and the app all include them. The eating day picks the count, but a lunch cooked ahead in a batch session is bought and taken from the pantry with its session, in the week it is cooked. Lunch guests eat the day's side salad too. At a lunch or a dinner the planner leans toward `guests` dishes (it always does on Sundays); breakfasts and snacks keep their fixed rotation. The value is a number of servings, 0 or more. `smp check` refuses any other key, so a guest never goes unnoticed.

`people[].away` says which meals a person does not eat at home. The keys are the ones `guests` uses, `<weekday>_<meal>` or `<YYYY-MM-DD>_<meal>`, and a dated key wins over the weekday key on its date. The value is one of three:

- `out`: the person does not eat this food. Their plate is left out of the shopping list, the pantry, the batch pot, the soaks and thaws, and the totals.
- `packed`: the person takes their portion and eats it somewhere else, such as lunch at work. Every quantity stays the same. The pages and messages only say that it is taken along.
- `home`: the person eats at home on that date. Use it to cancel a weekly value once.

The day the meal is eaten decides, not the day it is cooked. The side salad follows lunch. Nobody else's plate changes, and the person's calorie and protein targets stay as they are. When everyone is `out` and no guest comes, nothing is bought, cooked or thawed for that meal, and the pages and the chat say that nobody eats at home. `smp check` refuses any other key or value.

A pill with `days` shows, and counts for the lunch pills reminder, only on those weekdays. With `settings.health_export` (below), a person the export lists takes their pills from it instead of from here.

`equipment` is the kitchen's devices and tools, in your own words. The AI writes and changes recipes with only these, and where two of them do the same job (the oven and the air fryer, the pressure cooker and a pot) a step gives both, each with its temperature and time, so the cook chooses. Having a device is never a reason to use it: the rules say tasty, healthy food from real ingredients decides, never ultra-processed products, and the verifier checks it (see [how it works](how-it-works.md#the-verifier)).

`goal.mode` is `lose`, `maintain` or `gain`. `glp1` is optional: with it, plates are a little smaller for the three days after the weekly injection and a little larger from day 4, and lighter dishes are preferred early in the week.

## settings.yaml

Everything here is optional.

```yaml
locale: es                    # en, es; add a file to supermealplanner/locales to add a language
base_url: https://meals.example.org   # used for links in bot messages
stores:
  supermarket: {name: Supermarket, catalog: stores/supermarket.yaml}
  online: {name: Online shop, catalog: stores/online.yaml}
shopping:
  primary: supermarket        # the list is written for this store
  alternatives: [online]      # shown as "or at ..." and as its own list view
sections: {butcher: Butcher, greengrocer: Greengrocer}   # labels for ingredient sections
section_order: [pantry, greengrocer, butcher, frozen]   # sections in the order a store is walked (pantry, then fresh, then frozen); others follow A-Z
toppers:                      # suggested when a day falls short on protein
  - {label: "1 Greek yogurt", protein_g: 7, kcal: 120}
bot:
  enabled: true
  token_env: TELEGRAM_BOT_TOKEN
  chat_id: -1001234567890     # the household group; send /chatid in the group to get it
  people: {alex: 111111111, sam: 222222222}   # person id -> Telegram user id
  handles: {sam: "@sam_cooks"}  # optional: how to @mention someone; looked up from Telegram when left out
  admins: [alex]              # optional: whose yes approves what only an admin may (a plugin's pull request)
  reminders_for: alex         # optional: who a reminder set from the chat is for when it names nobody (the one who cooks), whoever asked or tapped it
  voice: true                 # transcribe voice notes; every one is answered, in the group too
  private_chats: true         # people in bot.people may also write to the bot privately
  voice_to_group: true        # what is said to the chef from the app happens in the group; false: in the person's private chat
  group_open: false           # true: anyone in the group may use the bot, not only bot.people
  sync_profile: true          # at start, set the bot's command menu and descriptions in Telegram
  share_logs_in_group: false  # true: the AI may discuss weigh-ins, binges, cravings and notes in the group
  history_scope: asked        # asked | all: which group messages are kept as AI context
  answer_scope: asked         # asked | all: which group messages the AI answers; all: every message of someone it answers, mention or not (keeps them all as context too)
  reminder_calendar: false    # true: a reminder the AI offers can also go in the calendar (a plugin with calendar tools)
  ask_first: true             # false: the bot makes the changes and sets the reminders the AI comes up with at once, with no Yes/No or reminder buttons, and accepts by itself what was still waiting; a person's own avoided foods, swaps, training days and pills reminder still wait for their yes unless they asked
  checkup_at: "08:00"         # the consistency check's morning run ("" turns it off); the plan check's turn follows it
  checkup_chat: null          # where that turn goes; null: the group (bot.chat_id)
  style: ""                   # the bot's voice in the chat, read by the AI after the formatting guide
  sticker_set: ""             # a Telegram sticker set the AI may send from by emoji; "": no stickers
  photo_hosts: []             # hosts the AI may send an image from by its address; []: no photos. Telegram
                              # fetches it with no tap: only hosts you trust, or a page the AI reads could send data away
  history: 20                 # recent messages the AI gets as context
  history_days: 0             # and every message of these last days (0: only `history`)
llm:
  provider: openai            # none | openai | anthropic | plugin
  base_url: http://ollama:11434/v1    # any OpenAI-compatible endpoint
  model: llama3.1
  api_key_env: LLM_API_KEY
  instructions: "Answer like a friendly home cook."
  timeout_s: 600
  auto_timeout_s: 1800        # a turn the bot asks itself (the plan check, the weekly review): nobody waits, it fixes and checks the week; the longer of this and timeout_s
  review_timeout_s: 1200      # one review of an answer once sent, or of the plan (complete()); unset: timeout_s
transcription:                # voice notes; optional
  provider: openai            # none | openai (any /audio/transcriptions endpoint) | plugin
  base_url: http://whisper:8000/v1
  model: whisper-1
  language: en
  timeout_s: 600
reminders:
  - {id: water, kind: message, text: "💧 Water, {names}!", at: ["11:00", "17:00"], people: [alex]}
  - {id: weigh-in, kind: message, text: "⚖️ Weekly weigh-in", at: ["08:30"], days: [monday]}
  - {id: shopping, kind: shopping, at: ["09:00"], days: [monday]}
  - {id: batch, kind: batch, at: ["12:00"]}
  - {id: defrost, kind: defrost, at: ["21:00"]}
  - {id: lunch-pills, kind: pills_lunch, at: ["16:00"]}
health_export:                # optional: each person's pills from a file another service keeps
  url: https://health.example.org/export.yaml
  token_env: HEALTH_EXPORT_TOKEN   # optional: sent as "Authorization: token <value>"
  cache: state/health/export.yaml  # the last good copy, inside the data folder; this is the default
  timeout_s: 5
```

**Health export.** Another service (a health record, a doctor's app) can own the household's medicines and supplements. `health_export.url` points at a YAML file of this shape; every other key in it is ignored except the ones the verifier reads (below):

```yaml
people:
  alex:                       # a person id from household.yaml
    meds:
      - {name: Vitamin D3, dose: 2000 IU, slot: breakfast, days: daily, food: "With breakfast"}
      - {name: Weekly shot, dose: 1 mg, slot: waking, days: [monday]}
      - {name: Sleep aid, dose: 5 mg, slot: as_needed}
```

The verifier also reads `allergies`, `intolerances`, `diet` and `fasting` of each person, and each medicine's `food` rule, from the last good copy, to check every answer that changes something, and the plan, against them ([how it works](how-it-works.md#the-verifier)). They go only to the AI provider, in a private chat only the asker's.

`slot` is one of the pill slots (`waking`, `breakfast`, `lunch`, `dinner`, `bedtime`) or `as_needed`, which is taken when needed and so never shows as a daily pill. `days` is `daily` or a list of weekdays. `food` becomes the pill's note. A slot or a day the app cannot place stops the data from loading, with a clear error from `smp check`; the file is then not kept. A person listed with `meds` takes their pills from the export (an empty list means none), and household.yaml's pills stay the fallback for a person the export leaves out.

The app fetches the file when the data loads: at start and every hour. It sends the ETag of the last good copy, so an unchanged file costs a 304, and keeps that copy at `cache` with a `.meta` file beside it. When a fetch fails (no answer within `timeout_s`, an error status, or something that is not an export), the last good copy is used; with no copy, everyone's pills come from household.yaml. `smp check` ends with one line per person saying where their pills came from. A check of a change from the chat never fetches: pills never change from the chat. Nothing logs the URL, the token or the file.

Reminder times are `HH:MM` in the household timezone; a bad time or an unknown `{placeholder}` is rejected when the data loads. Reminder kinds: `message` sends its text (`{names}` and `{today}` are filled in); `day` sends the whole day's menu (every meal, the side salad, the snack and the snacks to nibble on) with the day's page; `meal` sends today's `meal` (breakfast, lunch or dinner) with where it comes from and the recipe link; `shopping` links the week's list; `batch` lists today's batch dishes, only on batch days, and the eve of a session cooked the next morning (a lunch set with `cook` on its own day, the first day back from a pause) lists that one (unless the chat already set a reminder about one of its dishes for that evening), and on the eve of a session (paused or not) the ingredients marked `soak` to leave in water that night, with the quantity and the dish, and every evening (paused or not) the ingredients marked `frozen` that tomorrow's meals use, to take out of the freezer that night, with the quantity, the meal and the dish (a lunch cooked ahead too: what is frozen is served with the meal, like bread; nothing when tomorrow is paused); `defrost` fires only when tomorrow's lunch is in the freezer; `pills_lunch` asks each person with lunch pills who has not logged them yet; reminders due at the same time go as one message; `review` is the weekly review: at its time the bot asks the AI, as a message of its own, to check the coming week against what the household asked for, each person's health and the food bought that no dish uses, fix what does not fit with menu changes and tell the group what to do (a day before the shopping day suits it, e.g. `{id: revision, kind: review, at: ["18:00"], days: [sunday]}`). The `batch`, `defrost` and `shopping` messages say that day's tasks, the same list the Cook page and the day page show (docs/how-it-works.md), and a task's time on those pages is the time of the reminder that says it.

The `plugin` provider loads a Python file from the data directory that defines `complete(system, messages, settings) -> str` (sync or async). Use it for any model or gateway the built-in providers do not cover.

A plugin can also keep the conversation on its side, so each message sends only what is new instead of the whole history. It then defines `converse(turn, settings)` and, optionally, `forget(conversation, settings)`, which `/new` calls:

| `turn` key | what it holds |
|---|---|
| `conversation` | the id the plugin returned last time in this chat, or `None` |
| `rules` | the instructions; they stay the same from one message to the next |
| `context` | the household's data as of now: people, plates, the week, recent logs, the settings a change may touch |
| `new` | the messages the plugin has not seen yet (every recent message when `conversation` is `None`) |
| `history` | the earlier messages, a recap for when the plugin has to start over |
| `files` | `ingredients.yaml` and every `recipes/*.yaml`, as text, for a model that can read files |
| `attachments` | the photos and files sent with this turn's messages, each `{"name": "inbox/<message id>-<file name>", "mime", "data": bytes, "from": person id}` (below) |
| `chat` | `{"id": the Telegram chat id, "user": the Telegram user id of the person whose message started the turn}` (`user` is `None` when Telegram did not say who); a plugin that can read the chat's earlier messages somewhere else, such as an archive of the chat, uses it to look up this chat only |
| `incoming` | a function the plugin may call from its thread while it works: it returns the chat's messages that arrived since the last call, each `{"id", "role", "content", "ts"}` |
| `ask` | given only when the plugin defines `answer()`: a function that asks a person for a yes (below) |

Each message in `new` and `history` is `{"role", "content", "ids", "ts"}`: the app's ids of the chat messages merged into it and when the last of them was written (ISO 8601, UTC).

It returns the answer, or `{"text": ..., "conversation": id, "kept": true}`. The app keeps the id per chat and sends it back with the next message. `conversation: None` makes the next message carry the whole history again; `kept: false` (the plugin's side did not store this turn) sends these messages again with the next one. The app stops waiting after `settings["timeout_s"]`: `llm.timeout_s`, or the longer of it and `llm.auto_timeout_s` for a turn the bot asked itself; a plugin reads the limit from `settings["timeout_s"]`, but it cannot stop a plugin's thread: a plugin that waits on a remote turn should give up, and cancel that turn, a little before then, so a turn the app has stopped waiting for is never stored on the plugin's side.

**One answer per burst.** A chat's messages wait 2.5 seconds after the newest one, and a voice note of that chat still being transcribed holds them up to 30 seconds, so messages sent together get one answer. Messages that arrive while the answer is being written are handed to the plugin through `incoming()`; it names the ones its answer took into account with `"covers": [ids]` in its dict, and every handed-over message it does not name makes the next turn. An answer that covers one message replies to it; one that covers several is sent plainly. A plugin that never calls `incoming()` gets those messages in the next turn.

**Photos and files.** A photo, a video, a GIF, a round video note, a sticker or a file of any kind always reaches the AI, in the group too, like a voice note; its caption is the message, and its text names the file as `[photo: inbox/5-photo.jpg]`, `[video: inbox/7-video.mp4]`, `[animation: inbox/8-animation.mp4]`, `[video note: inbox/9-video-note.mp4]`, `[sticker: inbox/10-sticker.webp]` (`.tgs` or `.webm` when it moves) or `[file: inbox/6-recipe.pdf]`; a file keeps its own name and extension, made plain. Only a plugin with `converse()` gets them, in `attachments`; with any other provider the bot says it cannot look at them. The bot fetches each one from Telegram when its turn starts: 20 MB per file (Telegram's limit for bots) and 25 MB for one turn. A file too big, or one whose download fails, gets a short note under it, and the message still goes without the file. A photo sent while an answer is being written is not handed over through `incoming()`: it waits for the next turn, which carries it.

**Replies.** A message that replies to an earlier one, other than the bot's own, starts with what it points at: `(replying to luis's photo of 2026-01-14T17:46:40+00:00) Did you see it?`, with the sender (their person id, or their Telegram name), the kind (photo, video, animation, video note, sticker, voice note, audio, file or message) and when it was sent, in UTC. A reply carries no file, so a plugin that keeps the chat's earlier messages elsewhere finds the one meant by its sender and time; the time, not the message id, because the id the bot sees may differ from the one elsewhere.

**Edits.** An edited message still waiting goes with its new text. An edit of a message of the running answer reaches the plugin through `incoming()` as a correction with the old and the new wording; an edit of a message already answered starts a new answer with that correction and the answer it got; a group message that did not call the bot and now mentions it is answered. With `answer_scope: all` a group message without a mention was answered too, so its edit is handled as the edit of an answered one, still marked `[no mention]`: the correction may get a reaction, words or only its 👀, like the message itself. An edit that changes nothing, or starts with `/`, does nothing, and an edit is never a yes or a no. The chat log keeps the final wording. In a group, Telegram sends a bot edits of messages that do not mention it only when the bot is an admin.

**Choices.** The answer may offer the person a choice: `"options": ["Lentils", "Chickpeas"]` in the dict, or an ```` ```options ```` block at the end of the text with one `- label` per line (the built-in rules tell the model how). At most five, 40 characters each. The bot shows them as buttons under the answer; a tap by a person the answer was for is that person's next message, with the label as its text, and the buttons give way to the one chosen. Nothing waits for a tap.

**How answers look and act.** The AI writes light Markdown and the bot sends it as Telegram HTML (`render.py`): bold, italic, `++underline++`, strike, `||spoiler||`, code, links, headings, lists, `>` quotes, code blocks with their language, and a ```` ```fold ```` block as an expandable quote for the detail most people skip. A piece Telegram cannot parse goes again as plain text. The answer may end with a ```` ```telegram ```` block (`gestures.py`): `react: <emoji>` puts one of Telegram's reactions on the message answered (an answer that is only a reaction sends no text; if the reaction fails, the emoji goes as a message), `sticker: <emoji>` sends that sticker of `bot.sticker_set`, `photo: https://... | caption` sends an image by its address when its host is in `bot.photo_hosts` (three at most; Telegram fetches it with no tap, so only trusted hosts). A ```` ````document name.md | caption ```` block goes as a file (.md, .txt, .csv, .json or .ics, 200 KB, three at most), for a shopping list or a whole recipe. Anything else in a block is dropped, and each of these goes after the text on its own, so one Telegram refuses never loses the answer.

**Reminders.** When the answer tells someone to do something at a time (cook on Sunday afternoon, take the fish out of the freezer on Saturday night), the built-in rules have the AI list those steps: `"reminders": [{"when": "2026-01-18 18:00", "text": "Cook Monday's lunch", "person": "sam"}]` in the dict, or a ```` ```reminders ```` block at the end of the text with one `- 2026-01-18 18:00 | Cook Monday's lunch` line each (` | <person id>` at the end when it is for someone other than the person answered). Times are in the household's timezone; the bot keeps only times still to come, within 60 days, at most five. It posts them in one message under the answer, naming the people they are for, with buttons per reminder, each on its own row and naming the day, the time and the start of the reminder's text (`🔔 Sun 18, 18:00 · Cook Monday's lunch`): a reminder here (🔔), in the calendar (📅) or nothing (only «here» without `bot.reminder_calendar`). Only the people the answer was for and the people a reminder is for can tap. "Here" stores it in the database; the bot posts it in that chat at its time, naming the person, and says so when it is late (after a restart, for example). "In the calendar" starts a turn in which the AI is asked to add the event; that tap approves the turn's first ask when the ask adds an event at that very time (the plugin says so with `"action": "add"` and `"when"`, epoch seconds, in the request), and anything else is asked as usual. An offer nobody taps expires after 30 minutes and nothing is done. `/reminders` lists the reminders to come in that chat with a button to cancel each. A step that repeats every week is a reminder in `settings.yaml` instead. A reminder about a dish of the menu carries the dish and the day it is eaten: `"recipe": "hake-bake", "date": "2026-01-18"` in the dict, or a ` | dish hake-bake 2026-01-18` field at the end of its line. The bot keeps the link only when that day's menu has that dish, and when the menu later drops it (a swap, a new draw, a pause) it cancels the reminder by itself and tells only the AI, in one line of the chat's history that is never sent. Reminders set before 0.25 have no link and are left alone.

**👀 while it works.** In every chat (private, a group in either mode), each person's message the bot will answer gets 👀 the moment the bot receives it, even while it waits behind an answer being written in another chat (the bot writes one answer at a time): a mention, a reply, a plain line, a photo or a file, a voice note (on the person's own note, never on the bot's 🎤 echo of it), and an edit that starts an answer. A tap on a button, the bot's own messages and the turns the bot asks itself (the plan check, the weekly review, a follow-up) get none, and a message gets it once. It never holds the answer up: if Telegram refuses it, that is logged, tried again when the message's answer starts, and nothing else happens (no 👍 in its place). The 👀 never stands in for the answer: the message still gets one when its turn comes, after a failed turn or a restart too. Then words leave the 👀 there; an answer that is only a reaction replaces it with that reaction, on the messages it goes on; a turn that fails keeps it.

**Who the AI answers.** In the group the AI sees every message the app keeps (`history_scope: all`), but a message that did not mention the bot or reply to it reaches it marked `[not to you]`, and its rules say to act only on what is addressed to it.

With `answer_scope: all` the household does not have to mention the bot: every group message from someone the bot answers starts a turn, or joins the running one, exactly as a mention does (same wait for the rest of a burst, same queue across a restart, same edits). A message from a bot never does. These messages reach the AI marked `[no mention]` (`[not to you]` is not used in this mode), and its rules say: take in what the line tells you and act on it as if asked; answer with only a reaction (👍, seen and noted) unless it asks something or changes what someone has to do, then answer in words and say you took note; when it is talk between people with nothing for the bot, write only `[no reply]`. In this mode a person's message is never left with nothing to show for it. A reaction-only answer goes on every message of the turn, not only the last (a mention answered with only a reaction keeps it as before, and the messages without a mention beside it get it too). An answer that is only `[no reply]`, an empty answer, or any other answer that would show nothing in the chat (a change that says nothing, say) leaves the 👀 ("read") every message of the turn got when it started (and puts it on any that lacks it), posts no words and no error, and is not retried; the turn counts as answered and its messages do not go again with the next one. A reaction Telegram refuses (the chat's allowed reactions, a deleted message) is tried once more as 👍, then left; it never turns into words. One lost because Telegram did not answer (a timeout, 429 or 5xx) goes with the chat's next turn instead. A turn that fails before anything reaches the chat keeps the 👀 of its start and adds nothing: its messages join the chat's next turn, so that answer covers them too, and they stay queued across a restart. Nobody has to write again for them: they get a turn of their own 2 minutes after the failure, then 5 and 15 minutes after each further failure in a row, and the chat is told of a failure only once. They never join a turn the bot asked itself (the morning plan check, the weekly review). The bot strips `[no reply]` from any answer, so it never reaches the chat. A mention, a reply to the bot or a voice note still always gets words: a `[no reply]` answer to one of those is treated as a failed answer. A turn made only of messages without a mention that fails is not told to the chat, and the chat sees no typing indicator while it is written. A bare yes or no without a mention, from someone an offer waits on, stays context only and starts no turn, as in `asked` mode.

**Asks.** A plugin whose actions need a person's yes while it works defines `answer(request, decision, settings)`; the app then gives it `turn["ask"](request)`, with `request = {"id", "summary", "confirm_by": "asker" | "admins", "expires_at": epoch seconds}`. The bot posts the summary with Approve and Reject, replying to the message being answered. `asker` is the person the turn answers (the admins when it covers several people's messages); anyone else's tap is refused. On a tap the app calls `answer(request, {"approved": bool, "by": user id, "note": None}, settings)`, which returns `{"ok": bool | None, "error": str | None}`, and says done or failed under the ask. An ask nobody can answer, or one the bot cannot post, is answered at once with `approved: false, note: "no one could be asked"`; an edit of a message of the turn answers its open asks with `note: "editado: <the new text>"`. Past `expires_at`, or once the turn ends, the buttons go.

A plugin can also offer to do something outside the chat, such as opening a pull request with a change to the app. The app tells it that it can with `turn["proposals"] = True`; the plugin's answer then may hold `"proposals": [{"id": ..., "summary": ..., "confirm_by": ...}]`, with any other keys it needs. The bot posts each `summary` as plain text with Yes and No buttons and waits for a yes, as for a settings change, from the person who asked (`confirm_by: asker`) or from one of `bot.admins` (`admins`). An `admins` proposal raised in a private chat by someone who is not an admin is asked in the household group (`bot.chat_id`), where the admins can answer; without a group it is refused. A yes that replies to one of the bot's messages settles only what that message offered. The app waits on `act()` for up to an hour; a plugin should give up, and cancel its work, a little before then. On the yes it calls the plugin's `act(proposal, settings)` with the same dict and posts what it returns: a text, or `{"text": ..., "proposals": [...]}` with follow-ups, offered the same way. `confirm_by: none` is for a step that changes nothing, such as drafting a change for a person to review: it runs at once, in the background, and only for a household member. If the bot restarts while `act()` runs, it tells that chat on the next start that the work was cut off and has to be asked for again. Nothing in the app carries out a proposal by itself; the plugin decides what each one does.

### Changes from the chat

The AI ends its answer with a `change` block, and the app makes the change for the person who was talking. The block may change a short list of settings: `household.lunch_time`, `shopping_day`, `guests.<YYYY-MM-DD>_<meal>` for one day or `guests.<weekday>_<meal>` for every week (`null` removes either), `people.<id>.away.<YYYY-MM-DD>_<meal>` or `people.<id>.away.<weekday>_<meal>` for any person of the household (`out`, `packed` or `home`; `null` removes it), `batch.preferred_days`, `batch.sessions_per_week`, `batch.avoid_days`, `batch.start.<weekday>` (`null` removes it), the weekly `rules`, additions to the asker's own `avoid_ingredients`, the asker's own `swaps` and `training_days` (the whole new map or list; `training_extra_kcal` stays by hand), `shopping.primary` and `alternatives`, `sections`, `reminders` (a `pills_lunch` one only by a person it names, and never for someone else), `llm.instructions` (how the assistant answers: the whole new text, at most 12,000 characters, or its present length when it is longer; the confirmation shows only the lines that change), a new recipe, and some fields of a recipe that exists (`name`, `meals`, `tags`, `season`, `serves_note`, `video`, `steps`, `ingredients`, `nutrition`; never `id`, `kind` or how long it keeps). It may also add to and remove from a person's `chat_notes`, the facts the household told the assistant (at most 50 per person, 300 characters each). A person's `notes` are written by hand and the chat never changes them. Pills, the pills reminder, calorie and protein targets and goals are never on it. Avoided foods are often medical, so nobody can change another person's list, swaps or training days from the chat, and a food comes off a list only by hand. When the block says `asked: true` (the person asked for exactly this change), the bot makes it at once and answers with what changed, the commit id and how to undo it. Without it (the change is the AI's own idea) the bot shows the change in plain words and waits for that person to answer yes or no; in the group the answer has to reply to the bot or mention it, so an "ok" said to someone else is not a yes. Either way the limits above hold. A change that is refused is not made at all (when the bot asks first, what someone said was done of a step is kept, since it already happened), and the answer that told of it is not sent: the AI writes it again once, told why, and if that one is refused too, the chat reads only what was not saved. When the menu cannot be written after the files of the same change were saved, the files stay saved and the chat reads which part is saved and which is not. To save settings it pulls the data repo, edits the file (comments and layout stay), runs the same validation as `smp check` on a copy, and pushes one git commit, so every change can be reverted. That needs the data folder to be a git checkout and `SMP_GIT_WRITE_TOKEN` (a token that may push to the data repo). Without them the bot shows the change for a person to make by hand.

Recipe edits and notes go in the same block and are saved in the same commit:

```yaml
asked: true
recipes:
  porridge: {meals: []}            # only the fields that change; an empty meals list retires it from the plan
notes:
  - add: {person: ana, text: Works 9 to 14 on Tuesdays}
  - remove: {person: ana, text: Works 9 to 14 on Tuesdays}   # the exact text of a chat note
```

When a recipe loses a meal, the days already planned from tomorrow on get another dish for that meal, and the bot says how many.

The same block changes the menu with a `plan` list. Menu changes are written under `state/`, not to git, so they need no token ([how it works](how-it-works.md#changing-the-menu)):

```yaml
asked: true
plan:
  - set: {date: 2026-01-14, meal: dinner, recipe: tuna-salad}   # breakfast, lunch, side, snack, dinner
  - set: {date: 2026-01-15, meal: lunch, recipe: lentils, cook: 2026-01-13}   # cook: the day a lunch is cooked (an evening session before the day); refused if past or longer than the dish keeps
  - swap: {a: 2026-01-14, b: 2026-01-16, meal: dinner}          # without meal: the whole day
  - pause: {from: 2026-01-12, to: 2026-01-18}                   # both days included
  - resume: {from: 2026-01-15, to: 2026-01-18}
  - regenerate: {from: 2026-01-19}                              # a Monday
  - shift: {from: 2026-01-13, weeks: 1}                         # 1 to 4 weeks; the gap is paused
  - use: {date: 2026-01-14, meal: lunch, ingredient: bulgur, instead_of: bread, qty: 60}   # one planned meal
  - use: {from: 2026-01-12, to: 2026-01-18, ingredient: bulgur, instead_of: bread}       # every meal with it
  - restore: {from: 2026-01-12, to: 2026-01-18, ingredient: bread}   # the recipe's own ingredient again
  - undo: true                                                  # the last menu change, alone in the list
```

`use` swaps an ingredient in planned meals, never in the recipe file: on one day's meal (`date` and `meal`), or with `from` and `to` (both included, up to 92 days) on every meal of those days whose recipe lists `instead_of` (or only that `meal`). `qty` is the amount per reference serving; left out, the meal keeps the recipe's amount, and then both ingredients must be in the same unit. The swap is stored on the day in the plan file:

```yaml
- date: 2026-01-14
  lunch: lentils
  # ...
  swaps:
    - {meal: lunch, out: bread, use: bulgur, qty: 60}   # qty: null keeps the recipe's amount
```

Everything that reads a planned meal reads it with its swaps: each person's plate (a person's own `swaps` still apply on top in the dishes plated per person), the day and recipe pages for that day, the shopping list, the batch sheet (each container with its own day's swaps), the soak and thaw tasks and the cooking reminder, the consistency check and the reviewer. A swap is refused, like a dish, when it brings in a food someone avoids, or at dinner a food with a flag someone avoids at dinner (`avoid_flags_at_dinner`). It is refused too when it takes out of its meal a `legume`, `fish` or `oily-fish` flag the dish is counted for in the weekly rules, or a flag a person keeps eating (`keep_flags`, below): the ingredient it replaces has the flag and the one it uses does not. Days already eaten stay as they were, and a lunch already cooked keeps what is in its pot: only a food served at the meal (`frozen`, like bread) is swapped there. When a person starts avoiding a food a swap brings in, or a swap no longer meets these rules, the hourly check drops it from today on and the meal eats its recipe again. A `use` of an ingredient an earlier swap brought in replaces that swap (bread to couscous, then couscous to bulgur, is one swap of the bread); naming the recipe's own ingredient again removes it. Setting another dish in that meal drops its swaps, swapping two days moves them with the meal, and undo takes a swap back like any menu change. `restore` removes the swaps of that ingredient (named as the recipe lists it or as the swap uses it) from those days, and the confirmation names the recipe's own ingredient coming back. The recipe's nutrition stays as written: the swap changes what is bought and plated, not the day's kcal and protein figures.

The same block says what is at home with `pantry`: the amount at home now of each ingredient, in its unit (g, ml or units), `0` when it ran out. It is written to the database, not to git, so it needs no token either. It replaces whatever the pantry had of that ingredient; `0` also takes it off «I have it», so the list asks for it again ([how it works](how-it-works.md#the-pantry)).

```yaml
asked: true
pantry:
  rice: 1000      # there is a kilo of rice
  olive-oil: 0    # the oil ran out
  beef-mince: {qty: 500, use_by: 2026-01-17}                # the label's last good day
  green-beans: {qty: 800, frozen: true}                     # blanched and frozen
  chicken: [{qty: 600, frozen: true}, {qty: 400}]           # its parts: frozen, and in the fridge
```

Instead of the amount, an ingredient takes `{qty, use_by, frozen}`, or a list of those for the parts of it kept apart. `use_by` is the last day it is good, from its label: it replaces `keeps_days` for that part. `frozen: true` keeps it until its `use_by`, or 180 days without one. There is no separate thaw: food taken out of the freezer is set again without `frozen`, and its `keeps_days` run from that day. Every part of one ingredient is given together, since the line replaces all of it.

What someone says in words of a step (a cooking session, a soak, a thaw) is stored with `tasks`, the same as its Done and Not done buttons ([how it works](how-it-works.md)): the task's key, as the AI's facts list it, and `done`, `not_done`, or `unknown` to take an answer back. It is written to the database; a key the task list does not have is refused.

```yaml
asked: true
tasks:
  cook:2026-01-10:pm: done   # Saturday evening's session was cooked
```

An ingredient the data lacks is added with `ingredients`, new ids only: a name, a section and a store the data already uses, and any other field of [ingredients.yaml](#ingredientsyaml). A recipe in the same change may use it, and the shopping list buys it. It is one git commit like the recipes.

```yaml
asked: true
ingredients:
  basmati-rice: {name: Basmati rice, section: pantry, store: supermarket, unit: g}
recipes:
  chicken-curry: {ingredients: [{id: chicken-thigh, qty: 130}, {id: basmati-rice, qty: 35}]}
```

Whatever a turn does, the chat gets one message: the answer, then one line naming what the change touched (the recipe by its new name, the menu, the pantry) with the page that shows it, and the reminder offer with its buttons. A reminder the turn set, moved, reworded or cancelled is never announced in the chat: that line goes only into the chat's history, so the AI knows, and the reminder itself still goes out at its time. The field by field values go into the commit, never into the chat. An offer replaces the chat's earlier one. When the app refuses a change, the chat reads one plain line and the reason goes to the AI only.

### Environment

| variable | what it does |
|---|---|
| `SMP_DATA` | the data directory, `/data` by default |
| `SMP_GIT_PULL=1` | pull the data directory every hour when it is a git checkout |
| `SMP_GIT_TOKEN` | optional read token for that pull over https |
| `SMP_GIT_WRITE_TOKEN` | optional token that may push: lets the bot save changes made from the chat |

## ingredients.yaml

```yaml
chicken-thigh:
  name: Chicken thigh, boneless
  section: butcher            # any id; label it in settings.sections
  store: supermarket          # default store for this ingredient
  unit: g                     # g | ml | ud (units)
  kitchen: {name: thigh, g: 110}   # how a cook counts it; optional `plural` when the language rule fails
  flags: []                   # free tags: oxalate-high, gluten, lactose, fish, sweet, contact-irritant...
  soak: false                 # true for a dried pulse left in water the night before (chickpeas, beans)
  frozen: false               # true for what the household keeps in the freezer (bread): the evening before a day whose meals use it, the batch reminder says to take it out
  keeps_days: 2               # fresh food: the pantry counts it gone this many days after it came in; leave it out for what keeps until used up (pulses, oil, rice)
```

## recipes/<id>.yaml

```yaml
id: lentil-stew
name: Lentil stew with vegetables
meals: [lunch]               # breakfast, lunch, dinner, snack
kind: batch                  # batch (cooked in a session, reheated) | quick (<=25 min) | assemble (no cooking) | fixed (breakfast/snack staples)
minutes: 60
fridge_days: 2               # days it keeps cooked in the fridge after the cook day
freezes: true
protein: legume              # legume | fish | oily-fish | chicken | turkey | beef | pork | egg | dairy | mixed
tags: [legume, light]        # the planner reads: legume, fish, oily-fish, egg, salad, side, cold-soup, fried, light, hearty, guests, treat, out, ready
season: all                  # all, or a list of months 1-12
video: https://example.org/how-to-make-it   # optional
ingredients:
  - {id: brown-lentils, qty: 70}   # per reference serving, in the ingredient's unit
  - {id: carrot, qty: 60}
  - {id: olive-oil, qty: 8}
steps:
  - Sweat the onion, carrot and pepper in the oil.
ahead:                       # optional: what has to be done before the day it is eaten
  - {step: Cook the chickpeas, days: 1}       # days: at the latest this many days before (0: that day, before the meal)
  - {step: Roast the pepper, session: true}   # session: true counts on the cooking session before that day
nutrition:                   # per reference serving
  kcal: 520
  protein_g: 28
  fiber_g: 12
  sat_fat_g: 2.5
  salt_g: 1.0
  source: USDA
```

`ahead` lists what has to be ready before the day a dish is eaten, besides its own steps that day: cook the chickpeas, roast a pepper, make a dough. A dried pulse to soak needs no entry: its ingredient's `soak` says so, and it soaks the night before the earliest step that cooks it (the session's day, or the day `days` ahead). `session: true` means the recipe counts on the batch session in the 3 days before that day for the step; a session on the day itself counts as after the meal. The consistency check names a dish whose steps no reminder covers in time ([how it works](how-it-works.md#the-consistency-check)).

Tag and protein names can be in your language too: map them in `settings.yaml` under `tags` so the planner knows which of yours mean legume, fish, salad and so on. A recipe tagged `out` is a meal not cooked at home, such as eating out or food that guests bring. The planner never draws it, and guests at that meal add no servings. Each `out` lunch or dinner lowers that week's minimums (legumes, fish, oily fish) by one, never below 0, and does not count toward the repeat limit. A recipe tagged `ready` is portions already cooked at home that only need heating, such as what is left of a batch in the freezer. The planner never draws it, and a new draw keeps the ones already set. A day that has it for lunch gets no cooking session, on the pages or in the messages, and its ingredients still count on the list and in the pantry.

```yaml
tags:                        # settings.yaml, optional: your tag -> the planner's meaning
  legumbre: legume
  pescado: fish
  pescado-azul: oily-fish
  ensalada: salad
  guarnicion: side
  sopa-fria: cold-soup
  frito: fried
  ligero: light
  contundente: hearty
  invitados: guests
  capricho: treat
  fuera: out
```

## stores/<store>.yaml

```yaml
store: supermarket
name: Supermarket
region: "28001"
checked: 2026-10-10
products:
  chicken-thigh:              # ingredient id, products in order of preference
    - id: "3829"
      name: Boneless chicken thighs
      pack: {qty: 600, unit: g}    # one pack, in the ingredient's unit; loose produce: 1000 g and a note "sold loose"
      price_eur: 4.50
      url: https://shop.example/product/3829
      label: "Chicken thigh"       # ingredient text from the label
      clean: true                  # false = additives you avoid; used only when nothing clean exists
      note: ""
```

The list shows the first clean product, how many packs cover the week, and the estimated total per store.
