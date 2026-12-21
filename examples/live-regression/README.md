# Watch a regression run in Chrome

Ask FreeHand to run the regression skill in an application folder. A separate Chrome window opens.
Sign in there. After the configured page appears, a moving pointer, orange outline and numbered caption
show the control before each click. Closing that window stops browser interaction.

## Set up the FreeHand host

Use a FreeHand checkout with persistent stdio MCP support, Node 20 or later, npm, and Google Chrome.
On Windows run all four in Ubuntu on WSL2 with WSLg. The browser opens on the machine running the server.
Run the following from this directory with the desired FreeHand installation on PATH.

```sh
npm ci --ignore-scripts
npm test
bash register.sh
freehand mcp tools live-regression
```

The test opens Chrome on a local synthetic page. The registration adds this server to the user's
FreeHand settings. The expanded session ID and working directory distinguish persistent browser processes.
Start FreeHand at the application root. Keep every call there, using the same session. FreeHand expires
the server after five minutes without a request. Close it explicitly when done.

## Configure the application repository

Create `.agents/skills/regression/watch.json`. Use HTTPS or a local loopback HTTP address. Keep
credentials and tokens out of the URL. Choose a marker that remains visible on every authenticated view.
Selectors are CSS. A click needs exactly one visible match. Counts use visible matches only.

```json
{
  "url": "https://dev.example.org/",
  "signedInPath": "/workspace",
  "signedInSelector": "[data-testid=authenticated-shell]",
  "paceMs": 1500,
  "targets": {
    "filter": { "label": "Filter", "selector": "#filter" },
    "result": { "label": "Selection", "selector": "#selection" }
  }
}
```

Set `paceMs` between 650 and 3000 milliseconds. Add the instructions to
`.agents/skills/regression/SKILL.md`. If a regression skill already exists, incorporate the calls
into its cases. Use a known test dataset for expected counts.

```markdown
---
name: regression
description: Run a live browser regression check for the filter in the test workspace.
---

Tell the user to sign in directly in the Chrome window. Never collect credentials or perform login.
Run each of the following commands from the project root, in order. Set the Bash timeout_s to 260 for open.
Wait for READY before clicking. Stop at the first error and distinguish blocked checks from failures.
Always close the browser when finished. Tell the user which assertions passed or failed.

1. `freehand mcp call live-regression watch_open '{}' --timeout 240`
2. `freehand mcp call live-regression watch_click '{"target":"filter"}'`
3. `freehand mcp call live-regression watch_check '{"target":"result","count":1,"text":"Filtered"}'`
4. `freehand mcp call live-regression watch_close '{}'`
```

Start a new session in the trusted application folder and check `/skills`. Type `/regression` or
ask to run the regression skill. The model chooses whether to follow a natural language request.
An explicit skill invocation helps it find the intended instructions.

## Scope and recovery

- The server uses one temporary browser context and one tab. Login must return to the starting origin
  and the exact signed-in pathname in that tab within three minutes. Pop-up login can work if the
  original tab updates. No automatic password entry, video capture or session export is configured.
- The MCP exposes open, click, check and close. A check waits up to five seconds for the visible count.
  Optional text must match a substring on each element. Checks return counts and status, without page HTML.
  For asynchronous views, check a visible completion marker before asserting a count of zero.
  After a timeout or unknown click outcome, inspect the application before deciding whether to repeat it.
- Use a trusted project, safe test data and a low-privilege test account. A click can change application data.
  The server checks the origin and marker before and after a click. The page can change during the action.
  FreeHand has shell access. This tool limits its own calls and cannot constrain arbitrary shell commands.
- For a missing display, verify WSLg and Linux Chrome. For a missing skill, check the working directory
  and project trust. On login expiry close the run and start a fresh one. A new run requires a fresh login.
- To uninstall, close the active run and use `freehand mcp remove live-regression`. The registration
  points to the absolute server path. Register again if you move the checkout.
