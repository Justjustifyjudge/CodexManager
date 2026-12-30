# CodexManager

[简体中文](README.zh-CN.md) · English

A helper that watches over Codex during long work sessions. You set the direction. A separate model makes each choice inside the limits you set. Codex writes the code. While you are away, CodexManager keeps your project on that path. When you return, it shows what happened, what changed, and which decisions wait for you.

## Why we built it

"Big Sleep Theory" ("AI does the grinding, humans get the sleep") became popular at the end of 2026. Models get stronger every few weeks. Staying up late to polish prompts brings less value each time. The useful part of this idea is simple: give people their time back, and keep the direction with people.

A sleeping person still needs a clear-eyed shift manager. Codex can work all night. Choices about direction and quality belong to the human side. CodexManager takes that shift. It follows your chosen path, saves each step, and prepares a short briefing for the morning. You sleep well and wake up informed.

**Why use this with `/Plan`?** Each model has its own strengths and habits. Some cost little; some are strong. DeepSeek thinks fast and reaches a sharp judgment. GPT keeps checking small details, hashes, and smoke tests. Codex `/Plan` works best when a task splits into one clear table and ends in one delivery. Our work often splits into branches. The length shifts with each result, and the scope bends as we learn. That work needs a manager across the whole project cycle: who sets the next phase, saves a snapshot before a turn, pauses a branch, and brings you the choice when it matters. `/Plan` plans one version. CodexManager runs the cycle.

## Our SWE philosophy

Separate the brain, the table, and the hands. People act as the brain: they set direction and define what counts as done. A separate model acts as the table: it chooses the next step inside the limits you set. Codex acts as the hands: it carries out the work. Each direction change saves a copy of the earlier state, and each action leaves a visible record. Progress follows what you agreed to accept, and your attention goes to the choices that matter.

## What it does

- **Direction tree**: project phases linked as a parent-child tree. Each node keeps its direction, reason, and rollback point. A direction change saves the earlier state first.
- **Live chat**: send one sentence. Manager reads your project files and current state, replies in plain language, and lists every read, choice, and Codex task. When Codex is busy, new messages wait in a queue. You can pin a message or start it at once in a fresh session.
- **`/init` setup**: reads your docs and git history, writes starter facts and the first phase nodes, so a new project gets a useful tree within minutes.
- **Dashboard**: four simple pages (Overview, Direction Tree, Plans, Activity). Open any node to see its steps, chat, plans, and Codex tasks.
- **Light resource use**: serves on your own machine at `127.0.0.1:8792`, wakes a short-lived worker for each message, and stays quiet when idle.
- **Two languages**: switch between Chinese and English in the top bar.

## Screenshots

English UI:

![ManagerAgent English UI](docs/ui-preview-en.png)

Chinese UI:

![ManagerAgent Chinese UI](docs/ui-preview.png)

Direction tree dashboard (open any node to see its steps, chat, and Codex tasks):

![ManagerAgent direction tree dashboard](docs/ui-tree.png)

## Setup and start

You need Python 3.10+, the [Codex CLI](https://github.com/openai/codex), and a chat API in OpenAI format.

```bash
git clone https://github.com/Justjustifyjudge/CodexManager.git
cd CodexManager
cp config.example.json config.json
```

Open `config.json` and set `ds1214.url`, `ds1214.api_key`, and `ds1214.model`. Point `direction_tree.repo_root` at your project folder.

```bash
python -m unittest discover -s tests -p "test_*.py"
./start.sh
```

Open `http://127.0.0.1:8792/` in your browser. Send `/init` to build the baseline, then talk to Manager or click a quick command. For remote access, forward the port over SSH:

```bash
ssh -N -L 127.0.0.1:8792:127.0.0.1:8792 user@example.com
```

Stop both services with `./stop.sh`.

## License

MIT. See [LICENSE](LICENSE).
