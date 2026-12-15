# RimWorld Harness

A terminal app where a team of AI agents runs your RimWorld colony while you watch what they think and
steer them, in the spirit of Claude Code or opencode. Works with any OpenAI-compatible model server
(llama.cpp, llama-swap, Ollama...).

![A turn of an example colony: the chief, the plan, the alerts and the orders](docs/screenshot.png)

You say what you want ("three bedrooms and a kitchen"), and the team plans it, gives the orders to the game and checks on the
real colony that it happened. You can correct it at any moment, in your own words.

## First steps

Once it is [installed](#setup):

1. Open RimWorld and leave it at the main menu, or type `/open`.
2. `/model` shows the models of your server. Choose one.
3. `/games` shows your saves, and `/new My colony` creates a colony. The AI plays on a copy, never on your save.
4. `/goal three bedrooms and a kitchen` says what you are after. Without a goal, the colony survives and grows on its own.
5. `/play` starts. Each turn the game pauses, the team thinks, gives its orders and the game runs for a while.
6. Type an order whenever you want, such as `use stone for the kitchen`, or ask with `?why is nobody cooking`.
7. `/turns` shows what was done in each turn, and `/stop` saves and leaves the game paused.

`/help` explains the rest.

## How it works

Each turn the game pauses and the colony chief decides what matters now, gives each agent one task and sets what every
colonist works on. The agents (map, resources, defense, research, mood, construction, medical, quests) read the colony
and propose actions for their task, or none when there is nothing to do; the proposals are merged and sent to the game, and the game runs for a
while until the next turn. The harness makes playing easier, it does not referee: agents get free places to build
and farm and where the trees are, as suggestions, and when the game refuses an order they get its reason.

- **Three ways to give an order.** Shift+Tab (or `/mode`) changes what Enter does:

  | Mode | What happens to your order |
  | --- | --- |
  | `queue` | Waits for the next turn |
  | `steer` | Joins the current turn without discarding any work. Agents that had already started get it in the next turn, which begins right away |
  | `interrupt` | Cancels the turn, drops the previous orders and thinks again with this one. Queued orders and the goal stay |

  `/queue`, `/steer` and `/interrupt` do the same for a single order.
- **Fix and push the queue.** Up arrow brings the last queued order back to edit it. Ctrl+S sends the whole
  queue now: the turn starts over, keeping the orders already in force.
- **Goals that are checked.** `/goal three bedrooms and a kitchen` is split into steps, each with an agent in
  charge. Every turn the harness measures the steps on the real game (beds built, rooms closed, food stored),
  and that measure overrules whatever the AI claims. A met goal is consumed, and with no goal the colony simply lives on its own playbook: surviving, building and researching while you listen
  to what the agents say.
- **A base that makes sense.** Every turn the AI gets a drawing of the base, ready-made lots along a hall, and a review
  of each room: what it lacks, whether it can go and who is shut in, with the way out. It can take rooms down without
  opening their neighbors, and lay floors. `/base` shows you the same drawing.
- **What each turn took.** A clock shows how long the AI has been thinking or how long until the next turn, and every
  agent shows its time and the tokens it wrote. `/turns` lists the turns of this run or an older one, with times, tokens
  read and written, orders and score. Open one to see what mattered, what each agent asked and why the game refused an
  order, and press G to play on from it. `/prompt construction` shows everything an agent was told in the last turn, in one
  piece, to see what it knew; the last five turns are kept.

  ![One turn in detail](docs/turn.png)

- **Materials.** Everything ordered is priced with the game's own costs. What is missing becomes a task for the agent
  able to get it, with the place to cut, mine or make it, until the game shows the amount. The panel shows how it goes.
- **It reacts to what happens.** While the game runs, the harness listens to its letters and messages and watches
  everybody's health. A raid, a mad animal, a wound, hunger or a serious alert pauses the game, and only the agents it
  concerns answer it: the defense agent reads who attacks and where, who can fight and which weapons lie around, and
  sends people to fight; the medical agent sees to the wounded. Then the turn goes on with the time it had left. A
  fight already under way does not stop the game again, and what concerns the whole colony, like a death, starts the
  next turn at once.
- **Requests to the chief.** An agent that needs what is not its job, such as a workbench for its craft or a doctor for the wounded, asks the chief with its reason. The request stays open from turn to turn, kept with the game, until the chief says it is done or refused; the same thing asked twice is one request, and one forgotten for three days lapses.
- **Alerts get an answer.** The alerts on the right of the game's screen reach the chief with the game's own explanation
  and who they are about. It leaves each important one to an agent, and the panel shows who has it, for how many turns, and
  which got solved.
- **Not everything is for hunting.** Agents can tame the animals that are worth keeping, and win over the wild people who
  wander in. A colonist follows the animal and tries with the game's own odds, for as many turns as it takes.
- **Nothing useful left lying.** The resources agent sees what colonists leave alone: a raid's forbidden loot, the dead
  animals that are meat once butchered, the fallen with what they wore, and any attacker close to them. It can let the
  colonists take them, and they store whatever a stockpile accepts.
- **A room for each thing.** The agents can turn a free lot or a room into a kitchen, a dining room, a hospital, a workshop
  or any other kind of room the game knows, with the furniture placed where it fits and can be used. Each turn they see what
  every room is and what the base lacks.
- **Prisoners who join.** An enemy who falls can be captured and taken to a cell, where a warden feeds them and invites them
  to join, with the game's own times and odds. Beds for prisoners and patients are set like the bed's own buttons; with an
  older RIMAPI the harness sets them in a passing copy of the game.
- **Tools to ask while thinking.** An agent may ask what a building costs and what it still lacks, what a build menu
  offers now, how much of an item there is, where a free rectangle fits, what the ground of an area is, where a lot, room
  or colonist is, who is best at a skill, and where to cut wood or mine. Code answers with numbers: the agents write less
  than half of what they used to and get the sums right. The tools only look; orders still go through actions.
- **Quiet turns.** When everybody has work and nothing is wrong, the chief may order nothing: the team is not asked and the
  game runs twice as long, unless something happens. The map agent is asked again only when the map changed: a new
  building, zone or room.
- **Crafting and reserves.** Agents order workbenches to make things, meals included: a fixed amount, or "keep 10 in
  stock". They see what the colony really has near the base and a suggested reserve, to know when to use it, when to
  make more and when an emergency justifies spending it.
- **Your own agents.** `/agents` turns agents on or off, edits them or adds new ones; `/agent keeps the animals
  fed` has the AI write one for you to review. Each is a small text file in `data/agents/`, and changes apply
  from the next turn. There is a sample in [examples/agents](examples/agents).
- **Your games.** `/games` picks a save, `/new` creates a colony. The AI never writes over a save of yours: it
  continues on a copy named `<save> (AI)`, saved every turn, so a crash loses one turn at most. It also keeps a copy of
  each of the last turns (`<save> (AI) t12`) to go back to. `/save <name>` keeps the open colony under another name. If the game is closed, the mod is missing or the save does not exist, it says so.
- **Game knowledge.** A local search index is built from your own copy of the game, DLC included. Agents get
  the facts that matter for the goal and can ask questions that are answered on their next turn: first by the tools,
  with this colony's numbers, then by the game's data and the guides. The screen says how many got an answer.
- **Guides on playing well.** The chief and the agents get short advice that fits the moment, from a
  [guide](src/rimharness/guide.md) written for this harness, the tips inside your copy of the game, and your own
  guides: leave `.md` or `.txt` files in `data/guides/`. When none of them answers an agent's question, it looks for it
  in the [RimWorld wiki](https://rimworldwiki.com) (CC BY-SA 3.0). Only the words of the question are sent there.
- **Nothing runs behind your back.** Closing the window kills the AI and pauses the game. A turn that
  failed is not played: if the model stops answering, the game stays paused and the turn is tried again until it
  does; if less than half of the agents answer twice in a row, the run stops there and waits for you. The computer
  is kept awake meanwhile.

## Commands

Type what you want and press Enter to give an order, in any language, or `?question` to talk to the AI without giving one.
`/help` lists every command, `/help orders` explains a topic and `/help /steer` a single command.

| Topic | Commands |
| --- | --- |
| Playing | `/play`, `/stop`, `/pause` and `/resume` (Esc), `/interval`, `/quit` (Ctrl+Q) |
| Giving orders | `/mode` (Shift+Tab), `/queue`, `/steer`, `/interrupt`, `/push` (Ctrl+S), `/edit` (Up), `/remove`, `/goal`, `/clear` |
| Seeing what happens | `/turns`, `/base`, `/search`, `/prompt` |
| Games | `/games`, `/game`, `/new`, `/save`, `/open` |
| The AI and its team | `/model` (Ctrl+O), `/config`, `/language`, `/agents`, `/agent`, `/help` |

The AI writes in the language RimWorld is set to, so that names match the screen. `/language Spanish` changes it and
`/language game` goes back.

## Requirements

- Windows and RimWorld with the Harmony and [RIMAPI](https://github.com/IlyaChichkov/RIMAPI) mods enabled.
  Turn on "run in background" in the game options.
- The harness works with RIMAPI 2.0. A newer RIMAPI with endpoints for agents (not released yet) lets the AI do more,
  and the harness finds out by itself which version is installed:

  | With a newer RIMAPI | With RIMAPI 2.0 |
  | --- | --- |
  | Hands over what a quest's beggars ask for (`give`) | Says in its summary what to hand over, for the player |
  | Sets prison and hospital beds and what to do with a prisoner, each turn | Sets them in a passing copy of the game, loaded again |
  | Captures with the game's own job | Walks to the fallen and makes them a prisoner |
  | Marks animals to tame; the game's handlers do it | Follows the animal and forces each attempt, keeping the game's limits |
  | Dismisses the letters done with, each turn | Dismisses them now and then, in the passing copy |
- Python 3.14 or newer.
- A model server with at least 32K tokens of context per request. More parallel slots mean faster turns.

## Setup

You need [Python](https://www.python.org/downloads/) 3.14 or newer and [git](https://git-scm.com/downloads). Then, in this
folder:

```powershell
python install.py
.\rimworld-harness.cmd
```

`install.py` gets [RLE](https://github.com/AppSprout-dev/RLE) 0.7.4 (MIT), which drives the agents, next to this README,
applies [our patch](patches/rle-0.7.4.patch) to it and installs everything in `RLE/.venv`. Run it again after updating this
repository: it swaps the old patch for the new one. On Linux or macOS start it with `./rimworld-harness.sh`; the app was
made and tested on Windows, where Steam keeps RimWorld's saves.

Then follow the [first steps](#first-steps). Without a game chosen, `/play` starts a small test colony and keeps it as
`Test colony (AI)`, where the next `/play` carries on.

## Settings

Everything personal lives in `data/`, which git ignores: settings, goal, agents and backups of your autosaves.

**Models: `data/models.toml`.** Edit it with `/config`, which checks it before saving. It starts as a copy of
[examples/models.toml](examples/models.toml), where every setting is explained.

```toml
[servers.ollama]
url = "http://127.0.0.1:11434/v1"

[servers.openrouter]
url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"  # the name of the variable, never the key

[defaults]
max_tokens = 10000

[models."qwen3:8b"]          # only for this model
parallel = 2
[models."qwen3:8b".request]  # sent as is in every request
temperature = 0.6
```

**The app: `data/config.json`.** The app writes it when you change something. Keys without a command:

| Key | Meaning |
| --- | --- |
| `save_keep` | Turn snapshots to keep (10); `0` turns them off |
| `wiki` | Look up in the RimWorld wiki what nothing else answers (`true`); `false` keeps the agents offline |
| `reserve` | Suggested stock per colonist: `meals`, `medicine` or any def name, e.g. `{"meals": 4, "Steel": 40}` |

Set `RIMWORLD_DATA` if the game is not in a usual Steam folder.

## Tests

```powershell
$env:PYTHONPATH = "src"; RLE\.venv\Scripts\python -m pytest tests
```

They need neither the game nor a model. The end-to-end ones play whole turns with the real app and RLE against a
pretend game and model server.

To contribute, turn on the hook that stops a commit with keys, emails, saves or home folders in it:

```powershell
git config core.hooksPath .githooks
```

Unofficial fan project, not affiliated with Ludeon Studios.
