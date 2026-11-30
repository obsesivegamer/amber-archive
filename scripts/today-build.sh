#!/usr/bin/env bash
# Daily Today rebuild for the Dell-PLX user unit.
# systemd user sessions do not put node, pnpm, or bun on PATH. The env
# file (mode 0600) sets PATH and AI_NEWTAB_DIR. The Claude subscription
# token is read from a separate 0600 file. ANTHROPIC_API_KEY is removed
# before the build so the CLI cannot spend API credits.
set -euo pipefail

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { log "today build failed: $*"; exit 1; }

ENV_FILE="${AMBER_TODAY_ENV:-${HOME}/.config/amber/today.env}"
path_from_file=0

load_env() {
  local file="$1" line key value mode
  [[ -f "$file" ]] || die "env file missing: $file"
  mode="$(stat -c %a "$file")"
  [[ "$mode" == "600" ]] || die "env file must be mode 0600"
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    case "$line" in
      ''|\#*) continue ;;
    esac
    case "$line" in
      *=*) ;;
      *) die "env file has a line without =" ;;
    esac
    key="${line%%=*}"
    value="${line#*=}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "env file has a bad name"
    if [[ ${#value} -ge 2 && "$value" == \"*\" ]]; then
      value="${value:1:${#value}-2}"
    fi
    if [[ "$key" == "PATH" ]]; then
      path_from_file=1
    fi
    printf -v "$key" '%s' "$value"
    export "${key?}"
  done <"$file"
}

load_env "$ENV_FILE"
unset ANTHROPIC_API_KEY

if [[ -n "${TODAY_PATH:-}" ]]; then
  PATH="$TODAY_PATH"
elif [[ "$path_from_file" -eq 0 ]]; then
  PATH="${HOME}/.local/share/pnpm:${HOME}/.local/bin:${HOME}/.bun/bin:${HOME}/.nvm/versions/node/current/bin:/usr/local/bin:/usr/bin:/bin"
fi
export PATH

STATE="${AMBER_APP_STATE:-${HOME}/.local/share/amber/web-state}"
STAMP="${AMBER_TODAY_STAMP:-${STATE}/today.last-success}"
LOCK="${AMBER_TODAY_LOCK:-${STATE}/today.lock}"
TOKEN_FILE="${CLAUDE_CODE_OAUTH_TOKEN_FILE:-${HOME}/.config/amber/claude-code.oauth}"
TODAY_BUILD_CMD="${TODAY_BUILD_CMD:-pnpm today:build}"
TODAY_BUILD_TIMEOUT="${TODAY_BUILD_TIMEOUT:-1200}"
BUILDER="${TODAY_BUILDER:-today-build}"

[[ -n "${AI_NEWTAB_DIR:-}" ]] || die "set AI_NEWTAB_DIR"
[[ -d "$AI_NEWTAB_DIR" ]] || die "AI_NEWTAB_DIR is not a directory"
[[ -n "$TODAY_BUILD_CMD" ]] || die "TODAY_BUILD_CMD is empty"
[[ "$TODAY_BUILD_TIMEOUT" =~ ^[0-9]+$ ]] || die "TODAY_BUILD_TIMEOUT must be a number"
((TODAY_BUILD_TIMEOUT >= 1)) || die "TODAY_BUILD_TIMEOUT must be at least 1"
[[ -n "$BUILDER" && "$BUILDER" != *$'\n'* ]] || die "TODAY_BUILDER must be one line"
[[ -f "$TOKEN_FILE" ]] || die "oauth token file missing"
[[ "$(stat -c %a "$TOKEN_FILE")" == "600" ]] || die "oauth token file must be mode 0600"
command -v flock >/dev/null 2>&1 || die "flock is not on PATH"
command -v timeout >/dev/null 2>&1 || die "timeout is not on PATH"
case "$TODAY_BUILD_CMD" in
  pnpm|pnpm\ *) command -v pnpm >/dev/null 2>&1 || die "pnpm is not on PATH" ;;
esac

token="$(tr -d '\r\n' <"$TOKEN_FILE")"
[[ -n "$token" ]] || die "oauth token file is empty"
export CLAUDE_CODE_OAUTH_TOKEN="$token"
unset token

mkdir -p "$(dirname "$LOCK")" "$(dirname "$STAMP")"
old_umask="$(umask)"
umask 077
exec 9>"$LOCK"
umask "$old_umask"
if ! flock -n 9; then
  log "today build already running"
  exit 75
fi

log "today build starting in $AI_NEWTAB_DIR"
cd "$AI_NEWTAB_DIR"
set +e
timeout --foreground "$TODAY_BUILD_TIMEOUT" env -u ANTHROPIC_API_KEY \
  bash --noprofile --norc -c "$TODAY_BUILD_CMD"
code=$?
set -e
if [[ "$code" -ne 0 ]]; then
  log "today build failed ($code)"
  exit "$code"
fi

umask 077
tmp="$(mktemp "$(dirname "$STAMP")/.today-stamp.XXXXXX")"
printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$BUILDER" >"$tmp"
chmod 0600 "$tmp"
mv -f "$tmp" "$STAMP"
log "today build ok"
