"""Today rebuild wrapper and the health check that watches its stamp."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "scripts" / "today-build.sh"
HEALTH = ROOT / "scripts" / "health-amber.sh"


def _write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    checkout = tmp_path / "ai-newtab"
    checkout.mkdir()
    env_file = tmp_path / "today.env"
    token = tmp_path / "oauth"
    _write(token, "subscription-token\n", 0o600)
    lines = [
        f"AI_NEWTAB_DIR={checkout}",
        f"CLAUDE_CODE_OAUTH_TOKEN_FILE={token}",
        "TODAY_BUILD_CMD=true",
    ]
    _write(env_file, "\n".join(lines) + "\n", 0o600)
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["AMBER_TODAY_ENV"] = str(env_file)
    env["AMBER_APP_STATE"] = str(tmp_path / "state")
    env["AMBER_TODAY_STAMP"] = str(tmp_path / "state" / "today.last-success")
    env["AMBER_TODAY_LOCK"] = str(tmp_path / "state" / "today.lock")
    env["ANTHROPIC_API_KEY"] = "should-not-leak"
    env.update(extra)
    return env


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(BUILD)], env=env, text=True, capture_output=True, check=False
    )


def test_success_writes_stamp_and_strips_the_api_key(tmp_path: Path):
    probe = tmp_path / "probe"
    stub = tmp_path / "stub.sh"
    stub.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"key=${{ANTHROPIC_API_KEY-unset}}\" > {probe}\n"
        f"printf '%s\\n' \"tok=$CLAUDE_CODE_OAUTH_TOKEN\" >> {probe}\n"
        f"printf '%s\\n' \"path=$PATH\" >> {probe}\n"
        f"printf '%s\\n' \"cwd=$(pwd)\" >> {probe}\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = _env(tmp_path)
    env_file = Path(env["AMBER_TODAY_ENV"])
    env_file.write_text(
        env_file.read_text(encoding="utf-8")
        + f"TODAY_BUILD_CMD={stub}\nANTHROPIC_API_KEY=from-the-file\n",
        encoding="utf-8",
    )
    result = _run(env)
    assert result.returncode == 0, result.stderr
    body = probe.read_text(encoding="utf-8")
    assert "key=unset" in body
    assert "tok=subscription-token" in body
    assert "from-the-file" not in body
    assert "should-not-leak" not in body
    assert "should-not-leak" not in result.stdout
    assert "should-not-leak" not in result.stderr
    assert "subscription-token" not in result.stdout
    assert "subscription-token" not in result.stderr
    assert str(tmp_path / "ai-newtab") in body
    assert ".bun/bin" in body
    assert ".local/share/pnpm" in body
    stamp = Path(env["AMBER_TODAY_STAMP"]).read_text(encoding="utf-8").split()
    datetime.fromisoformat(stamp[0].replace("Z", "+00:00"))
    assert stamp[1] == "today-build"
    assert stat.S_IMODE(Path(env["AMBER_TODAY_STAMP"]).stat().st_mode) == 0o600


def test_timeout_does_not_write_a_stamp(tmp_path: Path):
    env = _env(tmp_path, TODAY_BUILD_TIMEOUT="1")
    env_file = Path(env["AMBER_TODAY_ENV"])
    env_file.write_text(
        env_file.read_text(encoding="utf-8") + "TODAY_BUILD_CMD=sleep 30\n",
        encoding="utf-8",
    )
    result = _run(env)
    assert result.returncode == 124, result.stderr
    assert "today build failed (124)" in result.stderr
    assert not Path(env["AMBER_TODAY_STAMP"]).exists()


def test_timeout_kills_a_descendant_and_releases_the_lock(tmp_path: Path):
    pidfile = tmp_path / "grandchild.pid"
    tree = tmp_path / "tree.sh"
    tree.write_text(
        "#!/bin/sh\n"
        "sh -c 'trap \"\" TERM; echo $$ > "
        f"{pidfile}"
        "; exec sleep 60' &\n"
        "wait\n",
        encoding="utf-8",
    )
    tree.chmod(0o755)
    env = _env(tmp_path, TODAY_BUILD_TIMEOUT="1")
    env_file = Path(env["AMBER_TODAY_ENV"])
    original = env_file.read_text(encoding="utf-8")
    env_file.write_text(original + f"TODAY_BUILD_CMD={tree}\n", encoding="utf-8")
    result = _run(env)
    assert result.returncode == 124, result.stderr
    assert pidfile.is_file()
    grandchild = int(pidfile.read_text(encoding="utf-8").strip())
    assert subprocess.run(["kill", "-0", str(grandchild)], check=False).returncode != 0
    env_file.write_text(original + "TODAY_BUILD_CMD=true\n", encoding="utf-8")
    again = _run(env)
    assert again.returncode == 0, again.stderr
    assert Path(env["AMBER_TODAY_STAMP"]).is_file()


def test_failure_does_not_write_a_stamp(tmp_path: Path):
    env = _env(tmp_path)
    env_file = Path(env["AMBER_TODAY_ENV"])
    env_file.write_text(
        env_file.read_text(encoding="utf-8") + "TODAY_BUILD_CMD=false\n",
        encoding="utf-8",
    )
    result = _run(env)
    assert result.returncode != 0
    assert "today build failed" in result.stderr
    assert not Path(env["AMBER_TODAY_STAMP"]).exists()


def test_flock_rejects_a_second_run(tmp_path: Path):
    ready = tmp_path / "holding"
    hold = tmp_path / "hold.sh"
    hold.write_text(f"#!/bin/sh\ntouch {ready}\nsleep 30\n", encoding="utf-8")
    hold.chmod(0o755)
    env = _env(tmp_path)
    env_file = Path(env["AMBER_TODAY_ENV"])
    env_file.write_text(
        env_file.read_text(encoding="utf-8") + f"TODAY_BUILD_CMD={hold}\n",
        encoding="utf-8",
    )
    first = subprocess.Popen(
        [str(BUILD)],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        second = None
        for _ in range(50):
            if ready.exists():
                second = _run(env)
                break
            if first.poll() is not None:
                break
            subprocess.run(["sleep", "0.05"], check=False)
        err = ""
        if second is None and first.stderr is not None:
            err = first.stderr.read()
        assert second is not None, err or "lock was not taken"
        assert second.returncode == 75, second.stderr
        assert "already running" in second.stderr
        assert not Path(env["AMBER_TODAY_STAMP"]).exists()
    finally:
        try:
            os.killpg(first.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        first.wait(timeout=5)


def test_loose_oauth_file_is_refused_and_not_printed(tmp_path: Path):
    env = _env(tmp_path)
    token = tmp_path / "oauth"
    token.chmod(0o644)
    result = _run(env)
    assert result.returncode != 0
    assert "mode 0600" in result.stderr
    assert "subscription-token" not in result.stderr
    assert not Path(env["AMBER_TODAY_STAMP"]).exists()


def _health_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bin_dir / "curl").chmod(0o755)
    (bin_dir / "tailscale").write_text("#!/bin/sh\nprintf '%s\\n' null\nexit 0\n", encoding="utf-8")
    (bin_dir / "tailscale").chmod(0o755)
    backup = tmp_path / "backup-stamp"
    backup.write_text(subprocess.check_output(["date", "-u", "+%s"], text=True), encoding="utf-8")
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["AMBER_HEALTH_PASSWORD"] = "pw"
    env["AMBER_BACKUP_STAMP"] = str(backup)
    env["AMBER_WEB_ENABLED"] = "0"
    env["AMBER_TAILSCALE"] = str(bin_dir / "tailscale")
    env.update(extra)
    return env


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_health_skips_today_until_the_timer_is_enabled(tmp_path: Path):
    env = _health_env(tmp_path, AMBER_TODAY_ENABLED="0")
    result = subprocess.run([str(HEALTH)], env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "amber-today disabled" in result.stderr
    assert "backup stamp is" in result.stderr


def test_health_fails_a_stale_stamp_and_accepts_a_fresh_pair(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    stamp = state / "today.last-success"
    homepage = state / "homepage.json"
    old = datetime.now(timezone.utc) - timedelta(hours=30)
    fresh = datetime.now(timezone.utc) - timedelta(hours=2)
    stamp.write_text(f"{_iso(old)} today-build\n", encoding="utf-8")
    homepage.write_text(
        '{"code":"export default function App(){return null}","timestamp":"%s","bytes":42}\n'
        % _iso(fresh),
        encoding="utf-8",
    )
    env = _health_env(
        tmp_path,
        AMBER_TODAY_ENABLED="1",
        AMBER_TODAY_STAMP=str(stamp),
        AMBER_HOMEPAGE_JSON=str(homepage),
    )
    stale = subprocess.run([str(HEALTH)], env=env, text=True, capture_output=True, check=False)
    assert stale.returncode != 0
    assert "newest today stamp is" in stale.stderr
    assert "homepage" not in stale.stderr.split("today stamp")[-1]

    stamp.write_text(f"{_iso(fresh)} today-build\n", encoding="utf-8")
    homepage.write_text(
        '{"code":"x","timestamp":"%s","bytes":1}\n' % _iso(old),
        encoding="utf-8",
    )
    old_page = subprocess.run([str(HEALTH)], env=env, text=True, capture_output=True, check=False)
    assert old_page.returncode != 0
    assert "newest homepage is" in old_page.stderr

    homepage.write_text(
        '{"code":"x","timestamp":"%s","bytes":1}\n' % _iso(fresh),
        encoding="utf-8",
    )
    ok = subprocess.run([str(HEALTH)], env=env, text=True, capture_output=True, check=False)
    assert ok.returncode == 0, ok.stderr
    assert "today stamp is" in ok.stderr
    assert "homepage is" in ok.stderr
