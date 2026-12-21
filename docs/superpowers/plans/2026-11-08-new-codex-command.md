# `/newCodex` Command Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development
> (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `/newCodex <name>` to start and name a Codex conversation in the dedicated `ai`
Zellij session.

**Architecture:** Extend the existing Matrix command handler and environment-driven command
configuration. Reuse one private named-pane spawning path for Claude and Codex, while the Zellij
bootstrap exposes host wrappers by prepending `$HOME/bin` to its inherited `PATH`.

**Tech Stack:** Python 3.14, asyncio, pytest, Ruff, ty, Bash, shellcheck, shfmt, Zellij, systemd

---

### Task 1: Codex pane command configuration

**Files:**
- Modify: `tests/test_config.py`
- Modify: `src/slackbot/config.py`

- [ ] **Step 1: Write failing default and override tests**

Add these assertions to `test_load_config_defaults`:

```python
assert cfg.new_codex_pane_command == ("codex",)
```

Add this test:

```python
def test_load_config_overrides_codex_pane_command(
    env_full: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SLACKBOT_NEW_CODEX_PANE_COMMAND", "/opt/bin/codex --profile matrix")

    cfg = load_config()

    assert cfg.new_codex_pane_command == ("/opt/bin/codex", "--profile", "matrix")
```

- [ ] **Step 2: Run the configuration tests and verify RED**

Run: `uv run pytest -q tests/test_config.py`

Expected: FAIL because `Config` has no `new_codex_pane_command` attribute.

- [ ] **Step 3: Add the Codex command setting**

Add this field beside `new_pane_command`:

```python
new_codex_pane_command: tuple[str, ...] = ("codex",)
```

Generalize the parser and load both commands:

```python
def _pane_command(env_name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(env_name)
    if not raw:
        return default
    return tuple(shlex.split(raw))
```

```python
new_pane_command=_pane_command(
    "SLACKBOT_NEW_PANE_COMMAND", ("claude", "--dangerously-skip-permissions")
),
new_codex_pane_command=_pane_command("SLACKBOT_NEW_CODEX_PANE_COMMAND", ("codex",)),
```

- [ ] **Step 4: Run the configuration tests and verify GREEN**

Run: `uv run pytest -q tests/test_config.py`

Expected: all tests pass.

### Task 2: `/newCodex` Matrix command

**Files:**
- Modify: `tests/test_matrix_commands.py`
- Modify: `src/slackbot/matrix_commands.py`
- Modify: `src/slackbot/__main__.py`

- [ ] **Step 1: Write failing command tests**

Pass `new_codex_pane_command=("codex",)` from `_handler`, then add these behavior tests. The
success assertions are:

```python
handled = await cmd.maybe_handle(
    room_id="!codex:server", text="/newCodex audit", msg_ts="$CODEX1:server"
)
assert handled is True
assert actuator.spawns == [
    {
        "session": "main",
        "command_argv": ("codex",),
        "initial_text": "rn audit",
        "delay_seconds": 0.01,
    }
]
assert ("$CODEX1:server", "hourglass_flowing_sand", "!codex:server") in matrix.reactions
assert ("$CODEX1:server", "white_check_mark", "!codex:server") in matrix.reactions
```

Add collision coverage:

```python
reg.upsert_session("existing", "/x", "main", "1", matrix_room_id="!codex:server")
reg.claim_name("existing", "audit")
handled = await cmd.maybe_handle("!codex:server", "/newCodex audit", "$CODEX2:server")
assert handled is True
assert actuator.spawns == []
assert any("already in use" in body for _, body, _ in matrix.in_thread)
assert ("$CODEX2:server", "x", "!codex:server") in matrix.reactions
```

Add failure coverage:

```python
actuator = _FakeActuator(raise_on_spawn=RuntimeError("zellij ai not running"))
cmd = _handler(reg, matrix, actuator)
await cmd.maybe_handle("!codex:server", "/newCodex audit", "$CODEX3:server")
assert any("Failed to spawn new Codex pane" in body for _, body, _ in matrix.in_thread)
assert not any(emoji == "white_check_mark" for _, emoji, _ in matrix.reactions)
```

Add exact parsing coverage:

```python
@pytest.mark.parametrize("text", ["/newCodex", "/newCodexx audit", "/newcodex audit"])
async def test_new_codex_rejects_malformed_commands(tmp_db_path: str, text: str) -> None:
    reg = Registry(tmp_db_path)
    reg.open()
    actuator = _FakeActuator()
    cmd = _handler(reg, _FakeMatrix(), actuator)
    assert await cmd.maybe_handle("!codex:server", text, "$CODEX4:server") is False
    assert actuator.spawns == []
    reg.close()
```

Extend the help command tuple assertion with `/newCodex`.

- [ ] **Step 2: Run the command tests and verify RED**

Run: `uv run pytest -q tests/test_matrix_commands.py`

Expected: FAIL because the handler constructor and dispatcher do not support Codex commands.

- [ ] **Step 3: Implement provider-specific dispatch over shared spawning logic**

Add `_NEW_CODEX_PATTERN = re.compile(r"^/newCodex\s+(\S+)\s*$")`, accept and store
`new_codex_pane_command`, and dispatch it before `_NEW_PATTERN`:

```python
m = _NEW_CODEX_PATTERN.match(stripped)
if m:
    await self._handle_new(
        room_id=room_id,
        name=m.group(1),
        msg_ts=msg_ts,
        command_argv=self._new_codex_pane_command,
        initial_text=f"rn {m.group(1)}",
        command_name="new Codex",
    )
    return True
```

Generalize `_handle_new` with this signature:

```python
async def _handle_new(
    self,
    room_id: str,
    name: str,
    msg_ts: str,
    *,
    command_argv: tuple[str, ...],
    initial_text: str,
    command_name: str,
) -> None:
```

Keep the existing collision response, then spawn with the supplied values:

```python
await self._matrix.react(msg_ts, "hourglass_flowing_sand", room_id=room_id)
try:
    await self._actuator.spawn_pane_with_command(
        session=self._zellij_session,
        command_argv=command_argv,
        initial_text=initial_text,
        delay_seconds=self._new_pane_delay_seconds,
    )
except Exception as exc:
    log.exception("spawn_pane_with_command failed for /%s %s", command_name, name)
    await self._matrix.post_in_thread(
        msg_ts,
        f"❌ Failed to spawn {command_name} pane: {exc}",
        room_id=room_id,
    )
    return
await self._matrix.react(msg_ts, "white_check_mark", room_id=room_id)
```

`/new` passes the Claude command, `/rn <name>`, and `command_name="new"`; `/newCodex` passes the
Codex command, `rn <name>`, and `command_name="new Codex"`.

Pass `new_codex_pane_command=cfg.new_codex_pane_command` from `src/slackbot/__main__.py`.

- [ ] **Step 4: Update help output**

Add:

```markdown
- `/newCodex <name>` — open a new Codex pane in the `ai` zellij session, named `<name>`
```

Keep the module docstring synchronized with both new-session commands.

- [ ] **Step 5: Run the command tests and verify GREEN**

Run: `uv run pytest -q tests/test_matrix_commands.py tests/test_config.py`

Expected: all tests pass.

### Task 3: Expose the Codex wrapper to the `ai` Zellij session

**Files:**
- Create: `tests/test_zellij_ai_bootstrap.py`
- Modify: `systemd/zellij-ai-bootstrap.sh`

- [ ] **Step 1: Write a failing bootstrap behavior test**

Create a temporary fake `zellij` executable that records `$PATH`, run the bootstrap with a
temporary `HOME`, and assert the recorded path starts with `<temporary-home>/bin:`:

```python
def test_bootstrap_prepends_home_bin_to_path(tmp_path: Path) -> None:
    commands = tmp_path / "commands"
    commands.mkdir()
    output = tmp_path / "path.txt"
    zellij = commands / "zellij"
    zellij.write_text('#!/bin/sh\nprintf "%s" "$PATH" > "$OUTPUT"\n')
    zellij.chmod(0o755)

    env = os.environ | {
        "HOME": str(tmp_path / "home"),
        "OUTPUT": str(output),
        "PATH": str(commands),
    }
    result = subprocess.run(
        ["bash", "systemd/zellij-ai-bootstrap.sh"],
        cwd=Path(__file__).parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert output.read_text().startswith(f"{env['HOME']}/bin:")
```

- [ ] **Step 2: Run the bootstrap test and verify RED**

Run: `uv run pytest -q tests/test_zellij_ai_bootstrap.py`

Expected: FAIL because the recorded path starts with the fake command directory.

- [ ] **Step 3: Prepend the wrapper directory**

After `set -euo pipefail`, add:

```bash
export PATH="${HOME}/bin:${PATH}"
```

- [ ] **Step 4: Run focused checks and verify GREEN**

Run:

```bash
uv run pytest -q tests/test_zellij_ai_bootstrap.py
shellcheck systemd/zellij-ai-bootstrap.sh
shfmt -i 2 -d systemd/zellij-ai-bootstrap.sh
```

Expected: all commands succeed without output other than pytest's pass summary.

### Task 4: Documentation and verification

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Document the command and deployment behavior**

Add `/newCodex <name>` to Usage and Implemented features. State that the `zellij-ai` bootstrap
prepends `$HOME/bin`, allowing host wrappers such as `$HOME/bin/codex` to supply the configured
model and permission policy. Document `SLACKBOT_NEW_CODEX_PANE_COMMAND` beside the existing pane
settings.

- [ ] **Step 2: Add the session log row**

Add this newest row to `## Claude Sessions`:

```markdown
| `ai-chatbot-codex` | Added `/newCodex` for named Codex panes and exposed `$HOME/bin` to the dedicated `ai` Zellij session. | 2026-11-08 |
```

- [ ] **Step 3: Run focused and repository checks**

Run:

```bash
uv run pytest -q tests/test_matrix_commands.py tests/test_config.py tests/test_zellij_ai_bootstrap.py
uv run ruff check .
uv run ruff format --check .
uvx ty check
shellcheck systemd/zellij-ai-bootstrap.sh
shfmt -i 2 -d systemd/zellij-ai-bootstrap.sh
git diff --check
prek run
```

Expected: every command succeeds with no warnings.

- [ ] **Step 4: Review, commit, and push**

Review `git diff` for scope and clarity, commit with an imperative subject no longer than 72
characters, then push `ai-zellij-session` to `origin` without force:

```bash
git add README.md src/slackbot/__main__.py src/slackbot/config.py \
  src/slackbot/matrix_commands.py systemd/zellij-ai-bootstrap.sh \
  tests/test_config.py tests/test_matrix_commands.py tests/test_zellij_ai_bootstrap.py
git commit -m "feat: add named Codex conversation command"
git push origin ai-zellij-session
```
