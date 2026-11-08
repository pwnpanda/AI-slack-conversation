# `/newCodex` Command Design

## Goal

Add a top-level Matrix command, `/newCodex <name>`, that starts a named Codex
conversation in the existing `ai` Zellij session.

## Command behavior

- Match exactly `/newCodex <name>`, allowing surrounding whitespace and requiring
  one non-whitespace name.
- Reject a name already used in the current Matrix room, using the same message and
  reaction behavior as `/new`.
- React with an hourglass before spawning and a check mark after a successful spawn.
- Start Codex through the existing `$HOME/bin/codex` wrapper. The wrapper and Codex
  configuration remain responsible for permission mode and model selection.
- Type `rn <name>` into the new pane. The existing Codex prompt hook intercepts this
  portable rename command, registers the session, and prevents it from reaching the
  model.
- Report spawning failures in the command thread and omit the success reaction.

## Implementation

Extend the existing Matrix command handler instead of adding another subsystem. Add a
Codex command setting alongside the Claude pane command, defaulting to `codex`, with an
environment-variable override for hosts that use a different executable.

Update the `ai` Zellij bootstrap script to prepend `$HOME/bin` to `PATH` before it creates
the detached session. Agent panes can then resolve the host's existing wrapper without a
hard-coded home directory or duplicated model and permission flags.

Share the name validation, collision handling, reactions, and pane-spawning mechanics
between `/new` and `/newCodex`. Keep provider-specific values limited to the executable
arguments, initial rename text, and user-facing failure context.

## Documentation

Add `/newCodex <name>` to the `/help` and `/?` output and to the README's implemented
features and usage documentation. Document the `$HOME/bin` path behavior and Codex
command override next to the existing new-pane settings.

## Tests

Add behavior-focused tests proving that:

- `/newCodex <name>` launches the configured Codex command and types `rn <name>`.
- existing names are rejected without spawning a pane;
- spawn failures are reported without a success reaction;
- incomplete or lookalike commands are ignored;
- `/help` and `/?` include `/newCodex`;
- the default and overridden Codex command configuration parse correctly;
- the Zellij bootstrap exports a path beginning with `$HOME/bin`.

Run each new test before implementation to confirm it fails for the missing behavior,
then run the focused command and configuration test files, Ruff, and the type checker.
