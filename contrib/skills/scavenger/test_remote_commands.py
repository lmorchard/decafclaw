"""Remote command construction: pure argv builders, shell quoting, env_id validation."""

import subprocess
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger.scavenger import HostConfig, validate_env_id


def _host(**overrides: Any) -> HostConfig:
    return HostConfig(
        name=overrides.pop("name", "box"),
        ssh_alias=overrides.pop("ssh_alias", "scavenger-box"),
        engine=overrides.pop("engine", "docker"),
        **overrides,
    )


AWKWARD_COMMAND = "pytest -k 'a and b' \"$HOME\" ; echo done"


# ---------------------------------------------------------------------------
# argv builders
# ---------------------------------------------------------------------------


def test_container_run_args_keeps_command_as_one_token():
    argv = sc.container_run_args(_host(), "alpine:latest", ["sh", "-c", AWKWARD_COMMAND])
    assert argv[:2] == ["docker", "run"]
    assert argv[-3:] == ["sh", "-c", AWKWARD_COMMAND]
    assert "-c" in argv


def test_container_run_args_round_trips_through_the_shell():
    argv = sc.container_run_args(
        _host(),
        "my image:latest",
        ["sh", "-c", AWKWARD_COMMAND],
        volume="/tmp/job dir/workspace:/workspace",
        workdir="/workspace",
        mem_limit="2g",
        cpus=4,
    )
    parsed = shlex_split(sc.remote_argv(argv))
    assert parsed == argv
    assert parsed[-1] == AWKWARD_COMMAND


def test_container_run_args_carries_limits_labels_and_volume():
    argv = sc.container_run_args(
        _host(device_flags=["--device", "/dev/dri"], needs_selinux_z=True),
        "alpine",
        ["sleep", "infinity"],
        name="scavenger-env-e1",
        detached=True,
        remove=False,
        volume="scavenger-vol-e1:/workspace:Z",
        workdir="/workspace",
        mem_limit="3g",
        cpus=2,
        network="none",
        labels={"scavenger.env_id": "e1"},
    )
    assert argv[:2] == ["docker", "run"]
    assert "-d" in argv and "--rm" not in argv
    assert ["--name", "scavenger-env-e1"] == _pair(argv, "--name")
    assert "--memory=3g" in argv
    assert "--cpus=2" in argv
    assert "--network=none" in argv
    assert "--pids-limit=16384" in argv
    assert ["--device", "/dev/dri"] == _pair(argv, "--device")
    assert ["--label", "scavenger.env_id=e1"] == _pair(argv, "--label")
    assert ["-v", "scavenger-vol-e1:/workspace:Z"] == _pair(argv, "-v")
    assert ["-w", "/workspace"] == _pair(argv, "-w")
    assert argv[-2:] == ["sleep", "infinity"]


def test_container_exec_args_passes_command_through_one_shell_word():
    argv = sc.container_exec_args(_host(), "scavenger-env-e1", AWKWARD_COMMAND, interactive=True)
    assert argv[:3] == ["docker", "exec", "-i"]
    assert argv[3] == "scavenger-env-e1"
    assert argv[4:] == ["sh", "-c", AWKWARD_COMMAND]
    assert shlex_split(sc.remote_argv(argv))[-1] == AWKWARD_COMMAND


def test_container_exec_args_quotes_env_vars():
    argv = sc.container_exec_args(
        _host(),
        "scavenger-env-e1",
        "true",
        env_vars={"B": "two words", "A": "a'b"},
    )
    assert argv[2:] == [
        "-e",
        "A=a'b",
        "-e",
        "B=two words",
        "scavenger-env-e1",
        "sh",
        "-c",
        "true",
    ]
    parsed = shlex_split(sc.remote_argv(argv))
    assert "A=a'b" in parsed
    assert "B=two words" in parsed


def test_container_rm_args():
    assert sc.container_rm_args(_host(), "scavenger-env-e1") == ["docker", "rm", "-f", "scavenger-env-e1"]


def test_volume_create_args_labels_volume():
    argv = sc.volume_create_args(_host(engine="podman"), "scavenger-vol-e1", {"k": "v with space"})
    assert argv == ["podman", "volume", "create", "--label", "k=v with space", "scavenger-vol-e1"]
    assert shlex_split(sc.remote_argv(argv)) == argv


def test_volume_rm_args():
    assert sc.volume_rm_args(_host(), "scavenger-vol-e1") == ["docker", "volume", "rm", "-f", "scavenger-vol-e1"]


def test_image_exists_args_per_engine():
    assert sc.image_exists_args(_host(engine="podman"), "img:1") == ["podman", "image", "exists", "img:1"]
    assert sc.image_exists_args(_host(engine="docker"), "img:1") == ["docker", "image", "inspect", "img:1"]


def test_image_build_args_never_uses_tmp_as_context():
    """The build context must not be /tmp.

    On macOS /tmp is /private/tmp, a shared directory whose foreign-owned
    entries (root ``__KMP_REGISTERED_LIB_*``, etc.) abort the legacy builder
    with "no permission to read from ...". Recipe images pipe the Dockerfile on
    stdin and never use the context, so it must be an empty, freshly-created
    directory instead.
    """
    argv = sc.image_build_args(_host(), "scavenger-recipe-x:abc")
    assert argv == ["docker", "build", "-t", "scavenger-recipe-x:abc", "-f", "-", sc.EMPTY_BUILD_CONTEXT]
    # The context is the token the remote shell expands, not a literal /tmp.
    assert argv[-1] == "$(mktemp -d)"
    assert "/tmp" not in argv
    assert "tmp" not in argv[-1].replace("$(mktemp -d)", "")


def test_image_build_args_renders_a_shell_expanded_context():
    """A literal /tmp is gone: the context survives remote_argv as a substitution."""
    rendered = sc.remote_argv(sc.image_build_args(_host(engine="podman"), "img:1"))
    # The command substitution must reach the remote shell, not be neutralized.
    assert "$(mktemp -d)" in rendered
    assert not rendered.rstrip().endswith(" /tmp")


def test_image_build_args_accepts_an_explicit_context():
    """A caller may pin a literal context directory (used by the job-dir path)."""
    argv = sc.image_build_args(_host(), "img:1", build_context="/var/empty/ctx")
    assert argv[-1] == "/var/empty/ctx"


def test_list_args():
    assert sc.list_containers_args(_host(engine="podman")) == [
        "podman",
        "ps",
        "--all",
        "--format",
        "json",
    ]
    assert sc.list_volumes_args(_host()) == ["docker", "volume", "ls", "--format", "json"]


def test_list_host_script_uses_quoted_engine_commands():
    script = sc.list_host_script(_host(engine="podman"))
    assert "podman ps --all --format json" in script
    assert "podman volume ls --format json" in script
    assert 'for f in "$HOME"/workspaces/*/' in script


# ---------------------------------------------------------------------------
# remote scripts built from argv
# ---------------------------------------------------------------------------


def test_job_remote_script_quotes_the_command():
    script = sc.job_remote_script(
        _host(),
        AWKWARD_COMMAND,
        "/tmp/scavenger-job-test",
        image="my image:latest",
        mem_limit="2g",
        cpus=2,
    )
    run_line = next(line for line in script.splitlines() if " run " in line)
    argv = shlex_split(run_line)
    assert argv[-1] == AWKWARD_COMMAND
    assert argv[-3:-1] == ["sh", "-c"]
    assert "my image:latest" in argv
    assert "2g" in " ".join(argv)


def test_job_remote_script_cleans_a_literal_job_dir():
    script = sc.job_remote_script(_host(), "true", "/tmp/scavenger-job-test")
    assert "/tmp/scavenger-job-test" in script
    assert "mktemp" not in script
    assert "trap" in script


def test_execute_job_quotes_command_in_remote_script():
    with patch.object(sc.subprocess, "run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="", stderr="")
        sc.execute_job(_host(engine="podman"), command=AWKWARD_COMMAND)
    script = mock_run.call_args[0][0][-1]
    run_line = next(line for line in script.splitlines() if " run " in line)
    assert shlex_split(run_line)[-1] == AWKWARD_COMMAND


def test_env_exec_quotes_command_for_container():
    seen = {}

    def fake_run_ssh(alias, command, **kwargs):
        seen["command"] = command
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    fleet = {"box": _host()}
    lease = sc.EnvReservation(
        env_id="e1",
        host="box",
        kind="container",
        created_at=0.0,
        expires_at=10**11,
        ttl_seconds=60,
        container_name="scavenger-env-e1",
    )
    with (
        patch.object(sc, "run_ssh", fake_run_ssh),
        patch.object(sc, "load_env_vars", return_value={}),
    ):
        sc.env_exec(fleet, lease, AWKWARD_COMMAND)
    argv = shlex_split(seen["command"])
    assert argv[-1] == AWKWARD_COMMAND
    assert argv[-3:-1] == ["sh", "-c"]


def test_env_create_quotes_image_and_volume_names():
    recorded = []

    def fake_run_ssh(alias, command, **kwargs):
        recorded.append(command)
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    fleet = {"box": _host()}
    with (
        patch.object(sc, "env_reap", lambda f: []),
        patch.object(sc, "find_lease", lambda f, e: None),
        patch.object(sc, "probe_host", return_value=sc.HostStatus(name="box", eligible=True)),
        patch.object(sc, "run_ssh", fake_run_ssh),
        patch.object(sc, "update_leases", lambda fn: None),
    ):
        sc.env_create(fleet, "e1", host_name="box", image="my image:latest", mem_limit="3g")

    create_line = next(cmd for cmd in recorded if " run -d " in cmd)
    argv = shlex_split(create_line)
    assert "my image:latest" in argv
    assert "--memory=3g" in argv
    assert "scavenger-vol-e1:/workspace" in argv
    assert "scavenger-env-e1" in argv


# ---------------------------------------------------------------------------
# env_id validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_id", ["e1", "my_env.1", "a" * 63, "A"])
def test_valid_env_ids_are_accepted(env_id):
    assert validate_env_id(env_id) == env_id


@pytest.mark.parametrize(
    "env_id",
    ["", "-leading", ".dot", "with space", "semi;colon", "dollar$var", "a/b", "ümlaut", "a" * 64],
)
def test_invalid_env_ids_are_refused(env_id):
    with pytest.raises(ValueError, match="Invalid env_id"):
        validate_env_id(env_id)


def test_env_create_core_refuses_invalid_env_id():
    with pytest.raises(ValueError, match="Invalid env_id"):
        sc.env_create({"box": _host()}, "bad;id", host_name="box")


def test_scavenger_env_create_tool_refuses_invalid_env_id():
    from contrib.skills.scavenger.tools import scavenger_env_create

    ctx = MagicMock()
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value={"box": _host()}):
        result = scavenger_env_create(ctx, env_id="bad;id", host="box")
    assert result.startswith("Error:")
    assert "Invalid env_id" in result


# ---------------------------------------------------------------------------
# env_sync down-path
# ---------------------------------------------------------------------------


def _ok_ssh(recorded):
    """A run_ssh stand-in that records commands and succeeds."""

    def fake_run_ssh(alias, command, **kwargs):
        recorded.append(command)
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    return fake_run_ssh


def test_env_sync_down_remote_tar_names_a_source(tmp_path):
    """The remote tar must be told WHAT to archive.

    `tar -czf - -C /workspace` with no source is an empty archive: tar warns on
    stderr and writes zero bytes, the local untar fails, and the agent sees only
    "Sync-down untar failed" with no clue why. The up-path always had the ".";
    the down-path did not.
    """
    calls = []
    fleet = {"box": _host()}
    lease = sc.EnvReservation(
        env_id="e1",
        host="box",
        kind="container",
        created_at=0.0,
        expires_at=10**11,
        ttl_seconds=60,
        container_name="scavenger-env-e1",
    )
    # The sync-down must land at least one entry or it now raises; seed the
    # local path so this test isolates the remote-tar argv check.
    (tmp_path / "payload.bin").write_text("x", encoding="utf-8")

    def fake_popen(argv, **kwargs):
        calls.append(list(argv))
        proc = MagicMock(returncode=0, stdout=MagicMock())
        proc.communicate.return_value = (b"", b"")
        return proc

    with (
        patch.object(sc.subprocess, "Popen", side_effect=fake_popen),
        patch.object(sc.os, "makedirs"),
    ):
        sc.env_sync(fleet, lease, "down", str(tmp_path))

    ssh_calls = [c for c in calls if c and c[0] == "ssh"]
    assert ssh_calls, f"env_sync(down) issued no ssh command; saw {calls}"
    argv = shlex_split(ssh_calls[-1][-1])
    assert argv[-1] == ".", f"remote tar has no source argument: {argv}"


def test_env_sync_down_empty_stream_raises_named_error(tmp_path):
    """A sync-down that lands zero entries must fail loudly, not report success.

    An empty-but-clean remote tar (or a container-exec that emits no stdout)
    extracts cleanly, exits 0, and used to be reported as "Sync down complete"
    while writing nothing — a silent data-loss signal (#2403).
    """
    fleet = {"box": _host()}
    lease = sc.EnvReservation(
        env_id="e1",
        host="box",
        kind="container",
        created_at=0.0,
        expires_at=10**11,
        ttl_seconds=60,
        container_name="scavenger-env-e1",
    )

    def fake_popen(argv, **kwargs):
        proc = MagicMock(returncode=0, stdout=MagicMock())
        proc.communicate.return_value = (b"", b"")
        return proc

    tmp_path.mkdir(parents=True, exist_ok=True)
    with (
        patch.object(sc.subprocess, "Popen", side_effect=fake_popen),
        patch.object(sc.os, "makedirs"),
        patch.object(sc.tempfile, "TemporaryFile") as tmp,
    ):
        tmp.return_value.read.return_value = b""
        with pytest.raises(sc.EmptySyncError) as excinfo:
            sc.env_sync(fleet, lease, "down", str(tmp_path))

    message = str(excinfo.value)
    assert "0 entries" in message, f"error does not report the empty result: {message}"
    assert "tar exit 0" in message and "ssh exit 0" in message, f"exit codes missing: {message}"


def test_env_sync_down_empty_stream_error_includes_remote_stderr(tmp_path):
    """The zero-entry error must carry the remote stderr when there is one."""
    fleet = {"box": _host()}
    lease = sc.EnvReservation(
        env_id="e1",
        host="box",
        kind="container",
        created_at=0.0,
        expires_at=10**11,
        ttl_seconds=60,
        container_name="scavenger-env-e1",
    )
    reason = "tar: /workspace: Cannot open: No such file or directory"

    def fake_popen(argv, **kwargs):
        proc = MagicMock(returncode=0, stdout=MagicMock())
        proc.communicate.return_value = (b"", b"")
        return proc

    with (
        patch.object(sc.subprocess, "Popen", side_effect=fake_popen),
        patch.object(sc.os, "makedirs"),
        patch.object(sc.tempfile, "TemporaryFile") as tmp,
    ):
        tmp.return_value.read.return_value = reason.encode()
        with pytest.raises(sc.EmptySyncError) as excinfo:
            sc.env_sync(fleet, lease, "down", str(tmp_path))

    assert reason in str(excinfo.value), f"remote stderr dropped from: {excinfo.value}"


def test_env_sync_down_returns_entry_count(tmp_path):
    """A successful sync-down reports how many entries landed (#2403)."""
    fleet = {"box": _host()}
    lease = sc.EnvReservation(
        env_id="e1",
        host="box",
        kind="container",
        created_at=0.0,
        expires_at=10**11,
        ttl_seconds=60,
        container_name="scavenger-env-e1",
    )
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    nested = tmp_path / "sub"
    nested.mkdir()
    (nested / "b.txt").write_text("b", encoding="utf-8")

    def fake_popen(argv, **kwargs):
        proc = MagicMock(returncode=0, stdout=MagicMock())
        proc.communicate.return_value = (b"", b"")
        return proc

    with (
        patch.object(sc.subprocess, "Popen", side_effect=fake_popen),
        patch.object(sc.os, "makedirs"),
        patch.object(sc.tempfile, "TemporaryFile") as tmp,
    ):
        tmp.return_value.read.return_value = b""
        count = sc.env_sync(fleet, lease, "down", str(tmp_path))

    assert count == 2, f"sync-down should report the landed entry count, got {count!r}"


def test_env_sync_down_reports_remote_stderr_on_failure():
    """A failing sync must say why, not just that it failed."""
    fleet = {"box": _host()}
    lease = sc.EnvReservation(
        env_id="e1",
        host="box",
        kind="container",
        created_at=0.0,
        expires_at=10**11,
        ttl_seconds=60,
        container_name="scavenger-env-e1",
    )
    reason = "tar: Cowardly refusing to create an empty archive"
    with (
        patch.object(sc, "run_ssh", _ok_ssh([])),
        patch.object(sc.subprocess, "Popen") as popen,
        patch.object(sc.os, "makedirs"),
        patch.object(sc.tempfile, "TemporaryFile") as tmp,
    ):
        tmp.return_value.read.return_value = reason.encode()
        ssh_proc = MagicMock(returncode=2)
        untar_proc = MagicMock(returncode=2)
        popen.side_effect = [ssh_proc, untar_proc]

        with pytest.raises(RuntimeError) as excinfo:
            sc.env_sync(fleet, lease, "down", "/tmp/whatever")

    message = str(excinfo.value)
    assert reason in message, f"remote stderr dropped from: {message}"
    assert "tar exit 2" in message and "ssh exit 2" in message


# ---------------------------------------------------------------------------
# ensure_remote_image build context
# ---------------------------------------------------------------------------


def test_ensure_remote_image_builds_in_a_fresh_temp_context(tmp_path):
    """The remote build command must create its own empty context and clean it up.

    Regression guard for the macOS ``/private/tmp`` failure: the build context
    must not be a shared directory like /tmp, and the temp directory must be
    removed after the build so repeated builds do not litter the host.
    """
    dockerfile = tmp_path / "opencode-dev.Dockerfile"
    dockerfile.write_text("FROM alpine\nRUN true\n", encoding="utf-8")

    build_commands = []

    def fake_popen(argv, **kwargs):
        build_commands.append(list(argv))
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = (b"", b"")
        return proc

    # image_exists must report missing (non-zero) so the build path is taken.
    def image_missing(*args, **kwargs):
        return subprocess.CompletedProcess([], 1, "", "")

    with (
        patch.object(sc, "run_ssh", image_missing),
        patch.object(sc.subprocess, "Popen", side_effect=fake_popen),
    ):
        sc.ensure_remote_image(_host(), "scavenger-recipe-opencode-dev:abc", str(dockerfile))

    assert build_commands, "ensure_remote_image never invoked a remote build"
    remote_cmd = build_commands[-1][-1]
    argv = shlex_split(remote_cmd)

    # The build context is a shell-expanded token created on the remote host,
    # never a shared directory like /tmp.
    assert "/tmp" not in argv, f"/tmp leaked into build argv: {argv}"

    # A temp directory under the user's own cache is created, exported as
    # BUILD_CTX, and cleaned up by a trap.
    assert "BUILD_CTX=$(mktemp -d" in remote_cmd, remote_cmd
    assert "trap" in remote_cmd and "rm -rf $BUILD_CTX" in remote_cmd, remote_cmd

    # The engine build argv must end with exactly one build-context argument,
    # and that argument must be the exported variable. Passing a second
    # context made `podman build` fail with "accepts at most 1 arg(s),
    # received 2", which silently left an edited Dockerfile unbuilt.
    assert argv[-1] == "$BUILD_CTX", f"build context must be the last argument: {argv}"
    engine_build = [i for i, tok in enumerate(argv) if tok == "build"]
    assert engine_build, f"no engine `build` subcommand in {argv}"
    after_build = argv[engine_build[-1] + 1 :]
    contexts = [tok for tok in after_build if tok == "$BUILD_CTX"]
    assert len(contexts) == 1, f"expected exactly one build context, got {argv}"


def test_ensure_remote_image_skips_the_build_when_present(tmp_path):
    """A present image short-circuits before any build command runs."""
    dockerfile = tmp_path / "x.Dockerfile"
    dockerfile.write_text("FROM alpine\n", encoding="utf-8")

    builds = []
    with (
        patch.object(sc, "run_ssh", lambda *a, **k: subprocess.CompletedProcess([], 0, "", "")),
        patch.object(sc.subprocess, "Popen", side_effect=lambda *a, **k: builds.append(a) or MagicMock()),
    ):
        sc.ensure_remote_image(_host(), "img:1", str(dockerfile))

    assert builds == [], "a present image should not reach the build path"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def shlex_split(text):
    import shlex

    return shlex.split(text)


def _pair(argv, flag):
    index = argv.index(flag)
    return argv[index : index + 2]
