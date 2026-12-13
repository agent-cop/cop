# Cop

[![PyPI](https://img.shields.io/pypi/v/agent-cop-relay)](https://pypi.org/project/agent-cop-relay/) [![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

**Cop is an open-source proxy that checks every LLM call and tool call your AI agent makes for prompt injection, risky actions and data leaks.** It sits between your agent and its model provider, and [Agent Cop](https://agent-cop.com) judges each call against **138 rules**, mapped to MITRE ATLAS and the OWASP Top 10 for agentic applications:

- prompt injection in what your agent reads (19 rules)
- risky actions: shell, payments, deletions (24)
- data leaving where it shouldn't (13)
- secrets and identity (10)
- poisoned tools and their answers (10)
- **behaviour analysis**: Cop learns your agent's habits and flags what is off its beat (12)
- and more: memory, cost, agent-to-agent, drift (50)

No account needed: `cop start` gets its own key, and every call is judged in Audit mode. With [an account](https://app.agent-cop.com/signup) on agent-cop.com, you also get alerts, the online dashboard and a mode per agent:

| Mode | What Cop does |
|---|---|
| **Audit** | Every call goes through. You get the logs, and an alert when a rule fires. |
| **Blocking** | A risky action is stopped before it runs (44 rules can stop one). Your agent is told it is not allowed and carries on with the rest of its task. |

Your model key never leaves your machine.

![How Cop checks a call: your agent calls the Cop relay on your machine; the relay sends the call to your model provider with your key, and the request and answer to Agent Cop with your cop- key only; Agent Cop sends back its verdict.](https://raw.githubusercontent.com/agent-cop/cop/main/docs/architecture.svg)

## Quick setup: one prompt

Paste this to Claude Code or Codex. It sets Cop up for your agent and tells you what it's doing at each step.

```text
Set up Cop for my AI agent: https://github.com/agent-cop/cop
Before each step, tell me in one short sentence what you are doing and why.

1. Install Cop: pipx install agent-cop-relay (no pipx: pip install agent-cop-relay).
2. Find where my agent sets its model provider's base URL, and tell me which provider it uses.
3. Start Cop: cop start (if cop is not found: python -m cop start, with the Python that has Cop; on Windows, if python
   opens the Microsoft Store: py -m cop start). It runs in the background, starts again if it stops, and starts with my
   session.
   If my agent's URL is not https://api.openai.com/v1 or https://api.anthropic.com, also set
   COP_OPENAI_BASE (or COP_ANTHROPIC_BASE) to it. Cop listens on http://127.0.0.1:4141 and remembers all this.
4. Show me the change, then point my agent at http://127.0.0.1:4141/v1 (Anthropic SDK: http://127.0.0.1:4141).
   Keep my provider key as it is.
5. Run my agent once and check that http://127.0.0.1:4141/api/log shows the call with "judged": true.
6. Tell me what you changed, what Cop sends to Agent Cop, how to stop Cop, and open http://127.0.0.1:4141.
```

Or by hand:

```bash
pipx install agent-cop-relay
cop start
```

No pipx? `pip install agent-cop-relay` works too; if `cop` is then not found (pip on Windows), run `python -m cop start` (`py -m cop start` if `python` opens the Microsoft Store). Cop gets its own key, no account needed; with an Agent Cop account, set `COP_KEY` to its `cop-` key first. Then point your agent at `http://127.0.0.1:4141/v1` (Anthropic SDKs: `http://127.0.0.1:4141`). Open `http://127.0.0.1:4141`: it is Agent Cop's console, on your agent (its background check, risks, tools, behaviour and logbook), opened with Cop's key, no account needed.

Cop runs in the background, starts again within seconds if it stops, and starts with your session (no admin rights needed), so your agent never loses its model because Cop stopped. `cop stop` stops it and removes that; `cop up` runs it in a terminal instead.

**Want a hand?** [Book a 15-minute setup call](https://cal.com/agent-cop/cop-setup-call): we put Cop in front of your agent together.

## n8n

Your AI Agent, its tools and your API key stay as they are. Tested with n8n 3.4.3.

**Self-hosted n8n**

1. `cop start` on the machine that runs n8n. Not OpenAI (OpenRouter, Groq, a gateway…)? Start it with `COP_OPENAI_BASE` set to your provider's URL, e.g. `COP_OPENAI_BASE=https://openrouter.ai/api/v1 cop start`.
2. In your OpenAI credential, set **Base URL** to `http://127.0.0.1:4141/v1`.
   n8n in Docker Desktop: `http://host.docker.internal:4141/v1`. n8n in Docker on Linux: run it with `--network host` (compose: `network_mode: host`) and keep `127.0.0.1`.
3. In the **OpenAI Chat Model** node, turn off **Use Responses API**: Cop checks Chat Completions.

Run your workflow, then open `http://127.0.0.1:4141`: every model call, tool call and tool result is there, judged.

**n8n Cloud** can't reach your machine, so it uses Cop online: [sign up](https://app.agent-cop.com/signup), add your agent and give Cop your provider key there. In n8n, set the credential's **API Key** to the agent's `cop-` key and **Base URL** to `https://app.agent-cop.com/v1`, then step 3 above.

## What goes where

| | |
|---|---|
| **Your provider** | Your agent's call, with your key, straight from your machine. |
| **Agent Cop** | The request and your provider's answer, with your `cop-` key only. The request goes out as it goes to your provider, so Agent Cop's checks start early (0.5.0). When something your agent read carries orders, the relay replaces it with Agent Cop's note and asks your provider again, so your agent carries on without it (0.6.0). Agent Cop runs its rules, keeps what it receives to improve them, and says what to do. |
| **Your machine** | Your provider key, and a log of every call (`~/.cop/log.jsonl`): the rules that fired, and those Agent Cop is still checking (0.6.2). |

If Agent Cop can't be reached, calls go through unchecked and the console says so. An action already held for your decision stays locked if the answer is lost on the way.

Without an account: Audit mode, up to 1,000 judged calls a day per installation and requests up to 256 KB; calls are kept 30 days. Above a limit, calls go through unchecked for a while.

Nothing may leave your network, not even to be judged? [Cop self-hosted](https://agent-cop.com/self-hosted/) runs the whole Cop on your own server, on invitation. It is not in this repository.

## Settings

Environment variables, all optional: `COP_KEY`, `COP_URL`, `COP_OPENAI_BASE` (OpenRouter, a gateway…), `COP_ANTHROPIC_BASE`, `COP_HOME`.

## License

Apache-2.0. The detection rules run on Agent Cop's side and are not part of this repository.
