# RimWorld Harness: guide for coding agents

A terminal app (Textual) where a team of AI agents plays a RimWorld colony and the player watches, steers and
sets goals. Read [README.md](README.md) for what it does for the player; this file is about changing it.

## Ground rules

- **This repository is public.** Never commit anything from `data/`, `runs/` or the player's saves, nor keys, emails,
  home folders, host names or addresses of real machines. `scripts/check_private.py` checks it; turn the hook on with
  `git config core.hooksPath .githooks`. Examples use `127.0.0.1` and made-up names.
- **Everything in the repository is in English**: code, comments, UI text, commits. The AI writes in the language of the
  game (`engine.language`), whatever the player speaks.
- **Player saves are sacred.** Only write saves the harness created (`data/games.json` lists them).
- **Prove it before saying it works.** Run the tests. If the change touches turns, agents, games or RLE, the
  end-to-end test must cover it: the bugs that reached the player lived between the pieces.
- **Help the model play; never referee.** The harness gives it eyes (data, sites, game facts), hands (actions) and
  memory (goal, refused orders). What is possible is the game's call: send the order and pass its answer back. Do not
  add rules, limits or checks the game does not have, and word hints as hints.
- **One commit per finished card**, starting with its number: `HARN-20: Give the team a chief`.
- Keep it small: no new dependency or layer without a real need.

## How a turn works

```
app.py ── starts ──> RLE process (run_scenario.py, harness "felix", patched)
   │  control.json: orders, pushes, pause ──>  │
   │  <── harness.jsonl: our reports           │ hooks.py: every call RLE makes into this package
   │  <── events.jsonl: RLE's events           │
                                               └─> RIMAPI mod (HTTP, port 8765) ──> RimWorld
```

Pause the game → read the colony → `survey` the base, free sites and stock → map analyst and colony chief → the other agents in
parallel → merge their actions → send them → run the game for `interval` seconds → repeat. An alarm while the game runs
pauses it and asks only the agents it concerns (`hooks.alarm`, RLE's `answer_alarm`); the turn then goes on with its time.

| File | Role |
| --- | --- |
| `app.py`, `screens.py` | The screen and the run; dialogs, colors and modes |
| `app_events.py`, `app_menus.py`, `app_input.py` | Parts of the app class: what RLE reports; the windows for games, runs, agents and models; what the player types and every command |
| `engine.py` | App settings, HTTP to the game and the models, the RLE process, keeping the computer awake |
| `models.py` | `data/models.toml`: servers and per-model settings |
| `games.py` | Choosing, creating, loading, saving; turn snapshots; why the game does not answer |
| `agents.py` | The team: built-in agents, the ones in `data/agents/*.md`, reloading them between turns |
| `chief.py` | The colony chief: priorities, one task per agent, and the only one that sets work priorities |
| `watch.py` | Listens to the game while it runs; who answers an alarm in a sub-turn, who attacks, the `attack` action, and weapons as a reserve like food |
| `goals.py` | The goal as steps, and the checks that measure them on the real game |
| `control.py` | RLE side of orders, interruptions and pauses; never plays a failed turn |
| `prompts.py` | What is added to every agent prompt: goal, orders, refused orders, game facts |
| `sites.py` | Free places to build and farm, and where the trees are, worked out every turn |
| `layout.py` | The base seen whole: lots, what stands and what is ordered, read from the game every turn |
| `layout_review.py`, `layout_orders.py` | Parts of `layout.py`: the review of each room and the drawing; the `room`, `demolish` and `floor` actions. They reach its memory as `layout.X` |
| `ledger.py` | Everything the colony was, one line per turn, kept with the game across runs (`data/ledger/`): the history for trends and forecasts |
| `requests.py` | What the agents ask the chief for, open until it answers, kept with the game (`data/requests/`, SQLite) |
| `history.py` | Reads the files of a run into turns: times, tokens, orders. The live screen and `/turns` share it |
| `supply.py` | What the ordered buildings still need, and the agent who gets it |
| `stock.py` | What the colony really has, suggested reserves, what lies forbidden or dead around the map, and the `craft` and `unforbid` actions |
| `places.py`, `rooms.json` | The kinds of room and their furniture, and the `furnish` action that makes a room whole |
| `prison.py` | Prison and hospital beds, the fallen, the prisoners, and the `capture` and `prisoner` actions |
| `letters.py` | The letters on screen that are done with (ended quest, raid over, old news), dismissed each turn when the mod can |
| `taming.py` | Which animals and wild people can be won over, and the `tame` action that goes on while the game runs |
| `help.py` | Every command by topic, for `/help` and for completing: a new command goes here and in the README |
| `alerts.py` | The game's alerts: what each means, which agent answers it and which got solved |
| `guides.py`, `guide.md`, `wiki.py` | How to play well: pieces of guides that fit the moment, answers to the agents' questions, and the wiki as the last resort |
| `quests.py`, `knowledge.py` | Active quests; search index over the game's own data files |
| `tools.py` | What an agent may ask while it thinks (costs, stock, free ground, where things are, skills) and the rounds of asking |
| `memory.py` | What the modules remember between turns: each registers its memory with `memory.keep`, and `memory.forget` starts them all from nothing |
| `hooks.py` | The only module the patched RLE imports |

## RLE and its patch

`RLE/` is third-party (MIT), ignored by git, version 0.7.4. Our changes live in `patches/rle-0.7.4.patch` and are marked
`Local change` in the code. After editing a file in `RLE/`, keep its untouched copy next to it as `<file>.orig` and
regenerate the patch from those pairs, with paths starting in `src/` or `scripts/`. Check that it applies to a fresh
clone of the tag; the CI does exactly that. Prefer code here plus one hook over more changes there.

## Tests

```powershell
$env:PYTHONPATH = "src"; RLE\.venv\Scripts\python -m pytest tests
```

- `test_turns.py`, `test_watch.py`, `test_base.py`, `test_knowledge.py`, `test_games.py`: units by topic, and the app
  without a run. Their fixtures are in `conftest.py` (`sandbox` starts every module from nothing) and the pretend
  colony pieces (`Ground`, `Bench`, `Crew`...) in `helpers.py`.
- `test_settings.py`: model settings, examples, the privacy guard.
- `test_end_to_end.py`: the real app and RLE play turns against `fake_world.py`, a pretend game and model over HTTP.

No test may touch `data/`, the real saves, the real game or a real model: patch the paths, as the fixtures do.

## Knowledge and copyright

`guide.md` is written for this repository in our own words. Never paste a wiki or somebody's guide into it: the tips of
the game and the player's guides are read from their computer, and `wiki.py` takes one short excerpt of one page when an
agent asks, with its address. The wiki's robots.txt does not allow training on it nor copying it whole.

## Things that already went wrong

- Textual's `call_from_thread` waits for the app: closing at that moment froze it. `HarnessApp` overrides it.
- The Felix SDK stores the helix as `_helix`; RLE agents have no `helix`.
- Every game path needs the full `/api/v1/` prefix, also through RLE's client. Use `127.0.0.1`: on Windows
  `localhost` costs two seconds per connection.
- "The game accepted the order" is not "it happened". A one-cell stockpile made RLE report a farm as already there,
  turn after turn. Measure the result.
- RLE counts only what lies in a stockpile and reports the colony's wealth as silver. `stock.survey` replaces those
  amounts in the state; take them from there, never from `resources.items` of the original state.
- The mod places plans without asking the game if they fit: a bed on a wall tears the wall down, a wall erases the planned
  door under it. `layout.py` checks what the game's own build menu would. The mod does not list pending plans either:
  `layout.json` remembers ours, and `things-at` confirms them cell by cell.
  Plans left by an earlier run were unknown: four stonecutter's tables waited while the builder placed a fifth. A newer
  mod lists them (`map/blueprints`); `supply` reads the game's list and its count of the materials still to bring.
  Marking a plan Deconstruct answers success and does nothing: three steel stonecutter's tables got built while the goal
  was to free the steel. A newer mod cancels plans by id (`map/blueprints/cancel`, the `cancel_plan` action), and every
  agent sees what the team ordered the turn before (`goals.ordered`).
  The first cancel_plan never reached the game: RLE skipped any action in its `_NEEDS_PAWN` list sent without a
  colonist and reported it as done, and `unforbid` had been skipped that way 17 times. A skip is now a failure with
  its reason; only actions that need somebody to do them belong in that list.
- The mod does not tell which walls are marked to come down either. `layout.marked` remembers them: a room going away
  must not count as a neighbor, and a new room must take the mark off the walls it uses.
- `map/destroy/rect` erases everything on a cell, people included. Only `layout._cancel` uses it, after looking.
- RLE took priority 1 as the most urgent and never told the model, which wrote 10 on emergencies: in every conflict the
  least important order won. Now 10 is the most urgent, and the prompt says so.
- A new game has manual work priorities off: the game then ignores the numbers 1 to 4 and reports 3 for everything. So
  no order about who does what first had any effect. `games._prepared` turns them on when loading.
- The mod counts only human enemies and its creatures have no name, and RLE reads every past incident as a threat with 0
  enemies: a mad squirrel nearly killed a colony while the defense agent said all was calm. `watch.survey` replaces the
  threats with the attackers that wounds and letters give away. Drafting somebody unarmed does not fight; `AttackMelee` does.
- The game drops a direct `Tame` job: it wants the animal marked, and RIMAPI 2.0 cannot mark it. Following it with the job
  `Follow` and forcing the interaction `TameAttempt` up close works, with the real odds. Forcing it skips the skill the game asks
  for and the 12 hours between attempts, so `taming.py` keeps both. RIMAPI 2.0's `map/animals` gives z as y, and its
  `designate/area` answers success to a type it does not know: a newer mod is told by its other routes (`engine.offers`).
- A newer RIMAPI (endpoints we wrote for it, not released yet) hands items over, sets beds and prisoners, says who is down, a prisoner or hostile, marks
  animals to tame and dismisses letters. `engine.offers` reads which routes the installed mod serves; every module that uses
  them keeps the RIMAPI 2.0 way too, and the tests run both (`engine._routes` is an older mod unless a test says otherwise).
- A prison bed only counts inside a prison cell: a closed room whose beds are all for prisoners, which the room works out
  when told. A Capture job with a bed the game does not accept is taken, then dropped at the pick-up without a word, and
  asking again in a loop let the fallen bleed out. `pawn/capture` lets the game choose the bed and says why not; the
  harness asks at most `prison.TRIES` times and passes the reason on.
- The mod cannot set a bed for prisoners or patients, nor what to do with a prisoner, and does not say who is down; the saved
  game has all of it. `prison.py` saves a passing copy between turns, changes it and loads it, only when there is something to
  set. `games.peek` and `games.reload` leave nothing on disk. The same copy takes old letters and those of ended quests off the right side of the screen (`games.tidy_letters`) when the mod cannot; a mod with `/api/v1/letters` lets `letters.py` do it each turn. Forcing `RecruitAttempt` would skip the game's rules: the
  harness sets the prisoner to be recruited and the wardens do the rest.
- A colony without a name stops the clock every 1000 ticks from the fourth day on, with a window that asks for one. The
  passing copy that `games.load` makes names it after the save, if the player did not.
- Loading saves many times in a row may bring the game down. Real checks load once or twice.
- RIMAPI 2.0 lists only the work that is on. The harness read a missing type as "can't do": the chief was told nobody
  could be a doctor, never turned Doctor on, and the wounded were neither tended nor fed in bed. Missing is off; a newer
  mod lists every type, with what a colonist can never do. `chief.care` tells the chief and the medic about wounds nobody
  tended and who could tend them; `chief.food`, when food runs short, who is on the work that brings more. The game does
  nothing nobody has on: knowing food is short is not enough, somebody must hunt, grow or cook.
- Raiders carry off whoever lies down and leave the map with them: two colonists were lost that way while the defense
  agent held the others back. RIMAPI 2.0 cannot order a rescue; the game does it only through somebody up, not drafted,
  with Doctor on. A newer mod has `pawn/rescue` (`watch.rescue`), and the danger text counts both sides before going out.
  The attackers were known only by the raid's letter and by animal wounds: in a game loaded mid-raid the kidnappers were
  invisible, defense said all was calm and the medic sent the doctor next to them, who was carried off too. A newer mod
  says who is hostile and who is down: `watch._look` counts every hostile standing on the map.
- RIMAPI 2.0 has no real delivery: its inventory edit creates the item in the receiver's hands and the stock does not go
  down. `give` uses the newer mod's `pawn/give-items`, the game's own job; with RIMAPI 2.0 it says it cannot. Weapons go
  through `equip`, where the colonist walks to the gun.
- Reasoning models spend tokens thinking: too low a `max_tokens` gives empty answers. Some servers close the thinking
  early to leave room for the answer, with a sentence of their own: at 10000 the chief's thinking was cut every turn,
  mid-sum. Look for it in the thinking before blaming the model.
- With no tool offered on the last round, the model wrote its next call as text and the plan never came. The last
  round also says in words that the plan is due (`tools.LAST`).
- If the computer sleeps, the model connection dies. The turn is retried with the game paused, never
  skipped. A turn that less than half of the team answered is not played either: see `control.turn`.

## Investigating a run

Each run leaves a folder in `runs/`: `harness.jsonl` (turns, goal plans, silences), `events.jsonl` (what each agent
answered, every order and its result, scores) and `rle.log` (HTTP and tracebacks). Start with `error` and failed
`action_exec` events, then compare what the agents believed with what the game had.
