# Daily Today rebuild

Nothing in this change enables the timer or runs a build on Dell-PLX. Enabling it needs the owner's yes.

The unit is a user service for `jerem` on WSL Ubuntu. It runs at 05:30 America/New_York, catches up after downtime (`Persistent=true`), and waits up to two minutes (`RandomizedDelaySec=120`) so it does not start on the exact minute. The script is `scripts/today-build.sh` in the amber-web checkout (`~/apps/amber-web`), the same tree `amber-web.service` uses.

`~/.config/amber/today.env` is mode `0600`. It sets `PATH` (node, pnpm, and bun are not on the systemd user PATH), `AI_NEWTAB_DIR`, and optionally `TODAY_BUILD_CMD` (default `pnpm today:build`). Copy `docs/ops/amber-today.env.example` and replace the paths with the ones an interactive login sees (`command -v node`, `command -v pnpm`, `command -v bun`).

The Claude subscription token is a separate file, `~/.config/amber/claude-code.oauth`, mode `0600`, one line, not in git. The script exports it as `CLAUDE_CODE_OAUTH_TOKEN`. It unsets `ANTHROPIC_API_KEY` and runs the build under `env -u ANTHROPIC_API_KEY`, so a key in the environment or the env file cannot be used. Do not put either secret in the unit or the env file.

A second run while one holds the lock exits 75 and does not write a stamp. The lock stays in the parent `flock` process. The build does not inherit it. A non-zero build, including the timeout (default 1200 seconds), leaves the previous stamp in place. The timeout puts the build in its own session and signals that session, so `pnpm`, node, and the Claude CLI stop with the shell. A process that ignores the first signal is killed. Success writes `~/.local/share/amber/web-state/today.last-success` as one line: UTC timestamp, a space, then `today-build`.

## Install, after approval

From the amber-web checkout, after that tree contains this script:

```bash
install -d -m 0700 ~/.config/systemd/user ~/.config/amber
install -m 0644 docs/ops/amber-today.service docs/ops/amber-today.timer ~/.config/systemd/user/
install -m 0600 docs/ops/amber-today.env.example ~/.config/amber/today.env
# Edit today.env. Then, separately, mode 0600:
#   ~/.config/amber/claude-code.oauth
systemctl --user daemon-reload
# Do not run this until the owner says so:
# systemctl --user enable --now amber-today.timer
```

`scripts/health-amber.sh` skips the Today check while `amber-today.timer` is disabled (`AMBER_TODAY_ENABLED=0` forces the same skip). Once the timer is enabled, the check fails when the success stamp or `homepage.json`'s `timestamp` is missing or older than 26 hours (`AMBER_TODAY_MAX_AGE`, default 93600). It reads the homepage file in app-state. It does not call the network for that timestamp.
