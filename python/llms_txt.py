"""llms.txt: one plain-text guide a user hands to any AI (ChatGPT, Claude, Gemini).

Facts that change with the code are read from the code: tools, permissions,
limits, script contract, fields, sandbox, examples, client configs. The prose is
here. No user data goes in: settings are always the shipped defaults, the token
is always a placeholder, and nothing reads the database.

    python llms_txt.py --write     rewrite <repo>/llms.txt
    python llms_txt.py --check     exit 1 when the committed file is out of date
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import mcp_agents
import mcp_server
import mcp_workbench  # noqa: F401  (registers its tools)
import script_backtest
import script_docs
import script_examples
import script_sandbox
from config import merge_with_defaults

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "<TOKEN>"
SCRIPTS_PAGE = "Strategies"  # its label in src/components/nav.ts
MAX_BYTES = 40_000        # about 10k tokens: free Gemini reads 32k tokens in all

PERM_LABEL = {
    None: "Always on",
    "trade": "When agent trading is Paper or Live",
    "unwind": "Its own orders (when agent trading is Paper or Live, or the app is Live)",
    "mcp_brain": "The Brain (on unless switched off on the Brain page)",
    "mcp_allow_research": 'Permission "Read collected data & run backtests"',
    "mcp_allow_scripts": 'Permission "Write & backtest strategy scripts"',
    "mcp_allow_script_run": 'Permission "Switch its own scripts on and off"',
    "mcp_allow_config": 'Permission "Change strategy settings" (on/off switches, live mode and risk limits need one more)',
}
# The shapes worth showing: a terminal command, Codex's own format, and the plain
# entry most other apps take.
SHOWN_CLIENTS = {"claude-code": "Claude Code (in a terminal)", "codex": "Codex and ChatGPT desktop",
                 "other": "Most other apps"}
SHOWN_EXAMPLES = ("model-gap", "trailing-exit", "big-sports")

INTRO = """\
# Krypt Trader

> Krypt Trader is a free, open-source desktop app (Windows, macOS, Linux) for Kalshi prediction markets. It trades on paper by default: real prices, imaginary money. An AI can connect to it, or write strategies for it from this file alone. Nothing in it has a proven edge.

This file is written for an AI helping a Krypt Trader user. It is the whole guide: you do not need a connection, a login or the web to use it. The user may have pasted it into a chat, or attached it.

### What to do first

- If the user already asked something, answer it. If not, say in one line that you have read the guide and offer: explain the app, write a strategy, fix a script, or connect an AI.
- Users are often beginners. Use short, plain words and give the exact page and button.
- Answer from this file. If something is not here, say you do not know. Never invent a feature, a price, a result or a setting.
- If you have Krypt Trader's tools (`get_status` and others), call them for live facts. If you do not, you cannot see the user's prices, positions or settings: ask for what you need.

### Honesty rules

- No strategy, example or AI here has a proven edge. Never promise or suggest profit. A liquid market's price is usually a better forecast than an AI's opinion, and fees eat small edges.
- Paper first, always. Do not push the user to trade real money. If they choose to, tell them to read their paper results first and that they can lose it all.
- A good backtest is a guess about the past, not proof. Changing a script until its backtest looks good makes it worse at telling the truth.
- This is not financial advice. The user must check that Kalshi's terms and their local law allow automated trading for them.
- Never ask for, or repeat, a Kalshi private key, an API key or the agent token. If one is pasted, tell the user to replace it.

### Kalshi in one minute

- Kalshi is a US exchange for yes/no questions ("Will it rain in New York tomorrow?"). Each contract pays $1.00 if its side is right and $0.00 if not (a few markets pay something in between).
- Prices run from 1c to 99c and read as chances: YES at 62c means the market says about 62%. Buying YES at 62c risks 62c to win 38c. NO costs about 100 minus the YES price.
- The bid is what buyers offer, the ask is what sellers want. Buying now costs the ask; selling now gets the bid. The gap is a cost.
- A trade that fills at once pays a fee, usually 0.07 x P x (1 - P) dollars a contract at price P: 1.75c at 50c, 0.63c at 90c. Some markets differ, and waiting orders are often free.
- You can sell before the end, or hold until the market settles. Each market settles on its written rules, not its title. Read the rules.
- A series holds events, an event holds markets. A market's id is its ticker, such as `KXBTC15M-...`.
- "Up/Down" markets ask if a coin ends a 15-minute window above its opening price. The end price is an average over the last minute, not the last tick.

### The app

Pages: Dashboard; AI Agents (connect an AI, limits, results); Terminal and My Book (look up any market, trade by hand); Strategies (small scripts, with examples to start from) and Backtest; Positions, Signals, History, Saved setups (the main bot); 15m Crypto; Perpetuals; Settings, API Keys, Remote (phone control), Privacy & logs; Agent Hub (a view of the agents at work); Help.

- **Paper** (the default) needs no Kalshi account and cannot send a real order. It starts with ${bankroll} of imaginary money. Paper cannot show your place in the queue or how your own order moves the price.
- **Live** uses the user's own Kalshi money. It needs a Kalshi key (API Keys page) and then Settings > Account > Go live. A user with no Kalshi account yet makes one from the sign-up button on the API Keys page: it is the authors' referral link (the app is free; the referral credit goes to them), and Kalshi gives the new account a bonus through it. An account made without it can still add the code, shown on that page, in Kalshi's app for 72 hours after sign-up. Each engine also has its own switch. Going back to Paper asks once: stops on real positions pause while the app is in Paper.
- **Stop all**, in the top bar, shows while something trades by itself, and switches all of it off. It does not sell positions or cancel waiting orders, and each part must be switched on again on its own page.
- A dash means "nobody knows this number". It never means zero.
"""

CONNECT = """\
### Connect an AI to the app

This lets an AI on the user's computer read markets, write down forecasts and trade on paper by itself.

1. Open Krypt Trader and keep it open. Go to AI Agents.
2. On AI Agents, find the AI app and press Connect. Krypt Trader adds one entry to that app's settings and keeps a backup of the old file.
3. Restart that AI app, then press "Copy the message" and paste it into a new chat.

One-click apps: {apps}.

No AI app? Press "Set up Autopilot" on the same page. It needs an API key, or a free model on the computer (Ollama, LM Studio).

ChatGPT, Claude, Gemini, Grok, Copilot and Perplexity **in a web browser or on a phone** cannot reach a program on the user's computer. There, use this file: you write, the user pastes. Do not tell the user to open the port to the internet or use a tunnel: the token can place trades.

An app that is not on the list: open "Any other AI app" there and copy the config. It holds the real token. The shapes below are only for checking a file that does not work. Address: `{url}` (streamable HTTP, header `Authorization: Bearer {token}`).

{client_shapes}

For programs without MCP there is an HTTP API at `{api}` with the same token (off until switched on, on AI Agents > Connection).

If it does not work:
- Cannot connect: the app is closed, or AI Agents > Connection > "Enable the MCP server" is off. "Run checks" there tests every link.
- 401, or the row says "out of date": the token or port changed. Press Repair.
- The user finds Krypt Trader in an AI app they did not connect: some apps read each other's settings (Devin, Grok Build and Warp do). It works as the agent of the app it was read from.
- 403 "switched off": that agent is off on AI Agents.
- `place_order` or `get_portfolio` is missing: agent trading is off, for example after Stop all. AI Agents > Trading and limits, set it to Paper, then restart the AI app. Another tool is missing: its permission there is off.
- An order is refused: the reply says why. Do not split or repeat the order to get around a limit.

### What a connected AI can do

The order of work: `get_status`, find a market, read its rules with `get_market`, `record_forecast` with an honest number, and only then `place_order`. Most markets should end with a forecast and no trade.

Default limits, enforced by the app: ${order} per order, ${day} a day, {positions} open positions, at least {edge}c of edge per contract after fees, stop after ${loss} lost in a day. A buy needs a forecast on that market from the last {ttl} minutes. Live orders wait for the user's OK. An agent can only sell what it bought. It can never change its own limits, see keys or switch Paper to Live. The Results tab scores every forecast against the market's price and gives no verdict before 30 settled markets.

Up to {agents} named agents, each with its own guide, rules and token.

{tools}
"""

SCRIPTS = """\
### Write or fix a strategy script

A script is a small Python file the app runs in a sandbox. When the user wants a strategy:

1. If the idea is unclear, ask at most two short questions (when to buy, when to get out). Otherwise start.
2. Reply with exactly ONE fenced python code block holding the whole script, even for a small fix. The app takes the first block it finds.
3. Under it, in two or three plain sentences: what it does, when it loses, what to change first.
4. Tell the user: {scripts_page} > "Make one with AI" > paste the reply at the bottom > "Add this strategy" > "Test it". If there are no past markets yet, press Download there. That brings 15-minute crypto markets only, with one price a minute, so results are rough. A script with only `decide_signal` is tested on signals this app saw itself, so a new user has nothing to test it on yet. Then, with the app in Paper, switch the strategy on, and switch on "Run my strategies". On Paper that uses imaginary money.

To fix a script, ask for the full code and the red error text. The usual cause is a value that was None. Never suggest "Trusted" mode: it removes the sandbox.

What scripts can trade: `decide` trades only the 15-minute crypto Up/Down markets. `decide_signal` follows big trades and fast moves the app spots in any category. Scripts cannot search Kalshi, read news or call the web. For that, connect an AI.

{contract}
#### Fields in `ctx`

Any of these can be None. Check before you compare: a script that crashes is switched off. {none_rule}. Chances and asks are 0..1, not cents. A name ending in `Pct` is in percent (0.05 = 0.05%), except `deltaPct`, `deltaSignedPct` and a position's `tpPct` and `unrealizedPct`, which are fractions (0.10 = 10%).

{fields}

#### Sandbox

- No import, class, async, global, nonlocal; no name starting with `__`; no attribute starting with `_`; no `.format()` (f-strings work).
- Allowed functions: {builtins}. Also `math` and `statistics`.
- About {budget_ms} ms a call. Keep running values in `state`, and keep lists short.

#### Limits on every script (defaults; the user can change them)

Highest entry price {entry}c (an "ask" order bids 1c more, so the highest ask that works is {top_ask}c). {size} contract an order unless the script says more, {contracts} at most. {open} open positions a script. Switched off after losing ${sloss} in a day. {enabled} scripts at once.

#### Keep in mind

{notes}

#### Examples

These work as they are. They are lessons, not tips. {count} starters come with the app: {names}.

{examples}
"""

LINKS = """\
## Krypt Trader

- [Source code and README](https://github.com/scripflipped/krypt-trader): what the app is, how to build it
- [Download](https://github.com/scripflipped/krypt-trader/releases/latest): installers for Windows, macOS and Linux
- [Disclaimer](https://github.com/scripflipped/krypt-trader/blob/main/DISCLAIMER.md): the risks, in full
- [Community and support](https://discord.gg/muzFKR657F): Discord

## Kalshi

- [Kalshi docs for AIs](https://docs.kalshi.com/llms.txt): index of Kalshi's own API docs
- [Kalshi's own AI connector](https://docs.kalshi.com/getting_started/mcp.md): reads markets and, after sign-in, the user's REAL account. It works in web chats and cannot place orders
- [How markets settle](https://docs.kalshi.com/getting_started/market_settlement.md): payouts and timing
- [Kalshi fees](https://kalshi.com/fee-schedule): the current fee for each market
- [Kalshi help](https://help.kalshi.com/): accounts, deposits, who can join
"""


def _tools() -> str:
    """Every tool, under the switch that shows it. A connected AI gets the
    arguments from the server; an AI reading this file cannot call them."""
    groups: dict = {}
    for t in mcp_server.TOOLS:
        groups.setdefault(t.perm, []).append(t)
    out = []
    for perm, label in PERM_LABEL.items():
        rows = groups.pop(perm, [])
        if rows:
            out.append(f"- {label}: " + ", ".join(f"`{t.name}`" for t in rows))
    if groups:
        raise ValueError(f"tools behind a permission with no label: {sorted(map(str, groups))}")
    return "\n".join(out).strip()


def _contract() -> str:
    """The script contract without its reply rule: here the AI may also explain."""
    _, mark, rest = script_docs.CONTRACT_DOC.partition("The first lines of the script MUST be")
    if not mark:
        raise ValueError("script_docs.CONTRACT_DOC no longer starts the way llms_txt expects")
    head, _, tail = (mark + rest).partition("# krypt-script v1\n")
    return head.rstrip() + "\n\n    # krypt-script v1\n    " + tail.replace("\n# description:", "\n    # description:", 1).lstrip()


def _fields() -> str:
    out = []
    for name, doc in script_docs.FIELD_DOCS.items():
        kind, _, text = doc.partition(" — ")
        kind = kind.replace("|None", "")
        live = (" (live only, None in backtests)" if name in script_backtest.LIVE_ONLY else
                " (None in a backtest on downloaded history)" if name in script_backtest.RECORDED_ONLY
                else "")
        out.append(f"- `{name}` {kind}: {text}{live}")
    return "\n".join(out)


def _apps() -> str:
    """The names on the connect screen, in its order."""
    ts = (ROOT / "shared" / "aiApps.ts").read_text("utf-8")
    return ", ".join(re.findall(r"\{ id: '[\w-]+', name: '([^']+)'", ts))


def _shapes(port: int) -> str:
    out = []
    for cid, name in SHOWN_CLIENTS.items():
        text = mcp_server.client_config(cid, port, TOKEN).strip()
        if text.startswith("{"):
            text = json.dumps(json.loads(text))
        out.append(f"{name}:\n```\n{text}\n```")
    return "\n".join(out)


def build() -> str:
    cfg = merge_with_defaults({})                  # shipped defaults, never the user's
    port = int(cfg["mcp_port"])
    base = f"http://127.0.0.1:{port}"
    rails = mcp_server._rails(cfg)
    ex = {e["id"]: e for e in script_examples.EXAMPLES}
    fill = {
        "bankroll": f"{cfg['paper_bankroll_usd']:,.0f}",
        "apps": _apps(), "client_shapes": _shapes(port), "token": TOKEN,
        "url": f"{base}/mcp", "api": f"{base}{mcp_server.API_PREFIX}",
        "order": f"{rails['maxOrderUsd']:g}", "day": f"{rails['dailySpendUsd']:g}",
        "positions": rails["maxOpenPositions"], "edge": f"{rails['minEdgeCents']:g}",
        "loss": f"{rails['dailyLossUsd']:g}", "ttl": rails["forecastTtlMin"],
        "agents": mcp_agents.MAX_AGENTS, "tools": _tools(),
        "contract": _contract(), "fields": _fields(),
        "builtins": ", ".join(sorted(k for k in script_sandbox.SAFE_BUILTINS
                                     if k not in ("True", "False", "None"))),
        "entry": cfg["script_max_entry_cents"], "top_ask": cfg["script_max_entry_cents"] - 1,
        "size": cfg["crypto15m_order_size"], "contracts": cfg["script_max_contracts"],
        "open": cfg["script_max_open"], "sloss": f"{cfg['script_daily_loss_usd']:g}",
        "enabled": cfg["script_max_enabled"], "scripts_page": SCRIPTS_PAGE, "count": len(ex),
        # The budget of one call, live and in a test: the code's own number.
        "budget_ms": f"{script_backtest.DECIDE_BUDGET_MS:.0f}",
        "names": ", ".join(e["name"] for e in ex.values()),
        # The same two texts the in-app guide has (script_docs), unwrapped. They
        # were only there: an AI in a web chat, which has this file and nothing
        # else, was never told that ctx.get does not replace a None, or that a
        # position is held to settlement.
        "none_rule": script_docs.NONE_RULE.replace("\n", " "),
        "notes": re.sub(r"\n +", " ", script_docs.STRATEGY_NOTES),
        "examples": "\n\n".join(f"```python\n{ex[i]['code']}```" for i in SHOWN_EXAMPLES),
    }
    # Not str.format: the contract and the configs are full of braces.
    body = re.sub(r"\{([a-z_]+)\}", lambda m: str(fill[m[1]]) if m[1] in fill else m[0],
                  INTRO + "\n" + CONNECT + "\n" + SCRIPTS)
    text = body + "\n" + LINKS
    if len(text.encode()) > MAX_BYTES:
        raise ValueError(f"llms.txt grew to {len(text.encode())} bytes (limit {MAX_BYTES}): cut, do not raise")
    return text


def main() -> int:
    out = ROOT / "llms.txt"
    text = build()
    if "--write" in sys.argv:
        out.write_text(text, "utf-8", newline="\n")
        return 0
    if not out.exists() or out.read_text("utf-8") != text:
        print("llms.txt is out of date. Run: python python/llms_txt.py --write")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
