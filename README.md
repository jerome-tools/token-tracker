# Token Tracker

See where your Claude usage goes: by project, by chat, by model. A menu bar app for macOS shows how much of your **weekly limit** you've used, and a local dashboard breaks it down.

Everything runs on your Mac. It reads the files Claude Code already keeps (read-only), prices every message at API rates, and never sends anything anywhere.

## Menu bar app

`Token Tracker.app` sits in the menu bar and shows how much of your weekly limit is used (e.g. `3%`). It turns orange from 70%.

- **Click** the icon: your usage by product and by project; click a project to unfold its chats.
- **Right-click** the icon: open the full dashboard, Start at login, Quit.

The app runs the tracker in the background itself, so you don't need to start anything else.

## Install

Needs Python 3 and the Xcode Command Line Tools (`xcode-select --install`).

```bash
git clone https://github.com/jerome-tools/token-tracker.git ~/TokenTracker
cd ~/TokenTracker
./build.sh install   # builds the app, copies it to /Applications, opens it
```

Keep the folder where you cloned it: the app runs `tracker.py` from there.

Without the app, run `python3 tracker.py` (or double-click `Start Token Tracker.command`) and open http://localhost:8765.

## Live split by product (Claude Code / Cowork / Chats)

Those numbers come from claude.ai, so they need the small Chrome add-on in `chrome-link/`. Set it up once:

1. In Chrome, go to `chrome://extensions`
2. Turn on **Developer mode** (top right)
3. Click **Load unpacked** and pick the `chrome-link` folder
4. Stay signed in to claude.ai in Chrome

Every minute it reads your claude.ai usage numbers (the same ones as Settings → Usage) and sends them to the tracker on your Mac. It sends no chats, cookies or passwords. Chrome needs to be open for the numbers to stay live; the page tells you when they stop updating.

## Cowork and API

- **Cowork:** the Chrome add-on also reads the cost of every Cowork run in the cloud (scheduled routines and Cowork chats) every 5 minutes. They show up grouped by routine, one row per day. To file a routine under a project, add it to `data/routine-folders.json`, e.g. `{"Morning brief": "Work"}`.
- **API:** your own tools can log each API request (time, model, token counts; never the text) as one JSON line to `~/Library/Application Support/Token Tracker/api-usage.jsonl`, and they show up too. [Typo Fixer](https://github.com/jerome-tools/typo-fixer) does this.

## Where the numbers come from

- **Code chats, projects, models, prompts, calls:** exact, from Claude Code's files on your Mac.
- **Cowork and Chats:** their share of this week comes live from claude.ai. Dollar amounts for them are estimates, scaled from Claude Code's exact cost for the same week.
- **Dollars** are what the tokens would cost at API prices, which is how extra usage is billed. They are not your subscription bill.

## Grouping by project

By default each chat is filed under its project folder (the folder Claude Code ran in).

If you keep all your projects in one folder, set it as your projects root and chats are grouped by their top folder inside it, like the Claude app's sidebar. Create `data/settings.json`:

```json
{ "projects_root": "~/Projects" }
```

Folders you renamed or moved can be mapped to where they belong now in `data/folder-map.json`, e.g. `{"Old Name": "New Name"}`. Quit and reopen the menu bar app after changing either file.

## License

MIT
