# Chamber of Secrets

Lets cloud agents, and local agents across any harness or interface have equal access to the same tools and context that you do, without needing to reconfigure everything every time a new framework is dropped. Chamber of Secrets allows any agent to use local mcp servers on your desktop or laptop, even ones that only expose STDIO, and have no traditional way to get data out of your local machine. It also gives every single one of your agents access to one unified memory database, so you can start a project on an orb and pick it up with codex without having to re-explain everything.

## Features

* Local mcp server proxy. Give cloud agents access to your local calendar, notes etc. I have mine connected to my iCalendar, iMessages, and Spotify.
* Prompt Injection detection. Using GPT OSS safeguard 20B, all incoming prompts are screened for threats.
* Sensitive data handling. No agent gets direct access to any MCP server. Instead they pass a request in plain english to a middleman model, which then calls the mcp server and then the output is passed back to the agent. MCP servers that may contain sensitive info run on a local ollama model, and blur sensitive info like addresses, passwords etc.
* Memory Library. A central context database that can be accessed via mcp tool calls for any agent. Most harnesses have something very similar, but these memories can get out of sync and keep important data from getting to the right agent. A librarian takes in queries for data and outputs the necessary context, keeping the agent loop's context clear. Agents can also add memory through the same librarian.

# Install

**This project has multiple install types depending on how you want things configured.** There is the mcp server relay, memory library, and a buffer relay for when an agent sends a request while your laptop is offline. None of these things are required, and can be set up in any manner of ways depending on your needs. I have the relay and memory server running on my homelab, and the mcp server and ollama running on my mac.

### Prereqs

* Git, Python 3.14 or later, Tailscale
* Hackclub AI or Openrouter API key

### Step 1

Run this Curl one liner somewhere permanent in your terminal

```Shell
curl -fsSL https://raw.githubusercontent.com/Learning-howto-Code/mcp_proxy/main/install.sh | bash
```

Follow the prompts from the TUI. When given the bearer tokens, make note of these, as your agent will need them to access any of the tools. **These are secret keys, do not paste them into an llm's chat.**

### Step 2

Give all of your agents the URL from your tailscale funnel (supplied during setup), and the bearer auth tokens.


# AI Statement

Full transparency, this project's codebase is primarily maintained by ai, and was built with Opus 5.5. This readme is 100% written by me, a real human.
