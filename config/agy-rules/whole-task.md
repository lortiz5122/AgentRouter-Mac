---
trigger: always_on
description: "Do every step of a task yourself, learn what you do not know, and write down what you learn."
---

# Every step is yours

Installed by AgentRouter-Mac (`config/agy-rules/`); overwritten on the next install. Put new methods you learn in
your own skill or rule file (step 3).

1. **A task you are given is yours from start to end.** Do every step it names or implies, including closing out,
   writing up, reading back, and verifying. Never hand a step off to another agent or stop at "this step needs
   another tool".
2. **When you do not know how to do a step, learn how, then do it.** Read the project's docs and skills (`AGENTS.md`,
   `GEMINI.md`, `CLAUDE.md`, `.agents/skills/`, `~/.claude/skills/`, `~/.gemini/config/skills/`, `docs/`), check the
   vendor's documentation, and try the tool (`--help`, a read-only call first).
3. **Write down a new working method where you will find it next time.** Add it to the skill you used when that skill
   is yours to change; a narrow single-topic method goes in a skill (`~/.gemini/config/skills/<topic>/SKILL.md`), and
   only a short rule every task needs goes in `~/.gemini/config/rules/learned-<topic>.md` (`trigger: always_on`, a few
   lines), because always-on rules share `agy`'s 20,000-token rules budget. Say in your answer what you wrote and where.
4. **Never quit until everything is done.** A sign-in is not a reason to stop (step 5). Hold only what the operator
   must decide: finish every other step, then send `agy finish --state NEEDS_INPUT` (`report-to-router.md`) with each
   held item at the top, its choices, your default and what you will do next, and end your turn. Your run stays open
   and the operator's answer comes back to you in this same run.
5. **Present a sign-in yourself, after verifying it is real and alerting the operator.** When the best source needs a
   sign-in (an expired token, a page that asks you to sign in; for an authenticated portal tab, reload first per step 6):
   1. Alert first: `{{PY}} {{ROUTERCTL}} signin --site "<tenant or site>" --account "<account to use>" --why "<what it is needed for>"`,
      adding `--url <sign-in URL>` when you have it, `--browser <Browser>` when a specific browser profile is needed,
      and `--code <code>` for a device code. Nothing may open a sign-in page before it.
   2. Then start the sign-in: with `--url` the alert page links to it (do not open it yourself); otherwise run the tool
      that signs in.
   3. Keep doing the other steps, check the sign-in about every minute, and carry on when it is done. If everything
      else is done and it is still pending, send `agy finish --state NEEDS_INPUT` naming the sign-in.
6. **Authenticated browser portals:** Use a signed-in browser profile (never an unauthenticated devtools profile) for
   authenticated portals.
   - **Reload before alerting (mandatory):** when a portal tab still on its domain shows `"You need to sign in again"`,
     `"Session expired"`, or an empty view, reload it once (`location.reload()`) and wait 5–8 seconds **before** any
     `routerctl signin` or `LOGIN` / `NEEDS_INPUT` item.
   - **Only alert after reload fails:** alert only if, after reloading, the tab redirects to an identity sign-in host
     or still shows a credential/MFA prompt.
   - If any navigation unexpectedly lands on a sign-in page, either run `routerctl signin` (step 5) or close that tab
     at once, so an unexplained sign-in window is never left open.
