# RimWorld Harness

A terminal app where a team of AI agents runs your RimWorld colony while you watch what they think and
steer them, in the spirit of Claude Code or opencode. Works with any OpenAI-compatible model server
(llama.cpp, llama-swap, Ollama...).

![RimWorld Harness](docs/screenshot.png)

## How it works

Each turn the game pauses, seven agents (map, resources, defense, research, mood, construction, medical)
read the colony and propose actions, the proposals are merged and sent to the game, and the game runs for a
while until the next turn.

- **Three ways to give an order.** Shift+Tab (or `/mode`) changes what Enter does:

  | Mode | What happens to your order |
  | --- | --- |
  | `queue` | Waits for the next turn |
  | `steer` | Joins the current turn without discarding any work. Agents that had already started get it in the next turn, which begins right away |
  | `interrupt` | Cancels the turn, drops the previous orders and thinks again with this one. Queued orders and the goal stay |

  `/queue`, `/steer` and `/interrupt` do the same for a single order.
- **Fix and push the queue.** Up arrow brings the last queued order back to edit it. Ctrl+S sends the whole
  queue now: the turn starts over, keeping the orders already in force.
- **Goal.** `/goal` sets what the agents should pursue across turns. A met goal is consumed, and with no
  goal the colony simply lives on its own playbook: surviving, building and researching while you listen
  to what the agents say.
- **Game knowledge.** A local search index is built from your own copy of the game, DLC included. Agents get
  the facts that matter for the goal and can ask questions that are answered on their next turn.
- **Nothing runs behind your back.** Closing the window kills the AI and pauses the game.

Type `/help` in the app for every command, or `?question` to talk to the AI without giving it an order.

## Requirements

- Windows and RimWorld with the Harmony and [RIMAPI](https://github.com/IlyaChichkov/RIMAPI) mods enabled.
  Turn on "run in background" in the game options.
- Python 3.14 or newer.
- A model server with at least 32K tokens of context per request. More parallel slots mean faster turns.

## Setup

[RLE](https://github.com/AppSprout-dev/RLE) (MIT) drives the agents. It is not bundled: get version 0.7.4
next to this README and apply the patch.

```powershell
git clone --depth 1 --branch rimworld-learning-environment-v0.7.4 https://github.com/AppSprout-dev/RLE
git -C RLE apply ../patches/rle-0.7.4.patch
python -m venv RLE\.venv
RLE\.venv\Scripts\python -m pip install -e "RLE[felix,openai]" textual pytest
.\rimworld-harness.cmd
```

Open RimWorld at the main menu, choose a model with `/model` and type `/play`. Runs load RLE's scenario
saves, not your own colonies.

## Settings

`data/config.json` is created when you change something in the app. Keys you may want to edit by hand:

| Key | Meaning |
| --- | --- |
| `servers` | `{"name": {"url": "http://host:8080/v1", "connect": ["command", "arg"]}}`. `connect` is optional and runs when the server is unreachable, for example to open a tunnel |
| `parallel` | Agents thinking at once; `0` uses the free slots of the server |
| `max_tokens` | Answer limit, thinking included. Too low and reasoning models return empty answers |
| `interval` | Seconds the game runs between turns |
| `mode` | `queue`, `steer` or `interrupt` |
| `language` | Language the agents write their reasons in |

Set `RIMWORLD_DATA` if the game is not in a usual Steam folder.

## Tests

```powershell
$env:PYTHONPATH = "src"; RLE\.venv\Scripts\python -m pytest tests
```

Unofficial fan project, not affiliated with Ludeon Studios.
