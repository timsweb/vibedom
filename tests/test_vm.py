import tempfile
import subprocess
from pathlib import Path
import pytest
import shutil
from unittest.mock import patch, MagicMock
from vibedom.vm import VMManager
from vibedom.project_config import Mount


def _mount(path):
    return Mount(host_path=path, name=path.name, read_only=False)

@pytest.fixture
def test_workspace():
    """Create a temporary workspace for testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir) / 'workspace'
        workspace.mkdir()
        (workspace / 'test.txt').write_text('hello')
        yield workspace

@pytest.fixture
def test_config():
    """Create a temporary config directory."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config_dir = Path(tmpdir)
        yield config_dir

@pytest.mark.integration
def test_vm_start_stop(test_workspace, test_config):
    """Should start and stop VM successfully."""
    vm = VMManager(test_workspace, test_config, mounts=[_mount(test_workspace)])

    vm.start()

    # Check container is running
    result = vm.exec(['echo', 'test'])
    assert result.returncode == 0
    assert 'test' in result.stdout

    vm.stop()

def test_detect_runtime_prefers_docker(test_workspace, test_config):
    """Should prefer Docker when both runtimes are available."""
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/' + cmd if cmd in ('docker', 'container') else None
        vm = VMManager(test_workspace, test_config, mounts=[_mount(test_workspace)])
        assert vm.runtime == 'docker'
        assert vm.runtime_cmd == 'docker'


def test_detect_runtime_falls_back_to_apple(test_workspace, test_config):
    """Should fall back to apple/container when Docker is not available."""
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/container' if cmd == 'container' else None
        vm = VMManager(test_workspace, test_config, mounts=[_mount(test_workspace)])
        assert vm.runtime == 'apple'
        assert vm.runtime_cmd == 'container'


def test_detect_runtime_uses_docker_when_only_docker(test_workspace, test_config):
    """Should use Docker when only Docker is available."""
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/docker' if cmd == 'docker' else None
        vm = VMManager(test_workspace, test_config, mounts=[_mount(test_workspace)])
        assert vm.runtime == 'docker'
        assert vm.runtime_cmd == 'docker'


def test_detect_runtime_raises_when_neither(test_workspace, test_config):
    """Should raise RuntimeError when no runtime found."""
    with patch('shutil.which', return_value=None):
        with pytest.raises(RuntimeError, match="No container runtime found"):
            VMManager(test_workspace, test_config, mounts=[_mount(test_workspace)])


def test_explicit_runtime_docker(test_workspace, test_config):
    """Should use Docker when explicitly specified."""
    with patch('shutil.which') as mock_which:
        mock_which.return_value = '/usr/local/bin/docker'
        vm = VMManager(test_workspace, test_config, runtime='docker', mounts=[_mount(test_workspace)])
        assert vm.runtime == 'docker'
        assert vm.runtime_cmd == 'docker'


def test_explicit_runtime_apple(test_workspace, test_config):
    """Should use apple/container when explicitly specified."""
    with patch('shutil.which') as mock_which:
        mock_which.return_value = '/usr/local/bin/container'
        vm = VMManager(test_workspace, test_config, runtime='apple', mounts=[_mount(test_workspace)])
        assert vm.runtime == 'apple'
        assert vm.runtime_cmd == 'container'


def test_explicit_runtime_raises_if_not_available(test_workspace, test_config):
    """Should raise RuntimeError when explicit runtime not found."""
    with patch('shutil.which', return_value=None):
        with pytest.raises(RuntimeError, match="Docker runtime requested but not found"):
            VMManager(test_workspace, test_config, runtime='docker', mounts=[_mount(test_workspace)])


def test_start_uses_apple_runtime(test_workspace, test_config, tmp_path):
    """start() should use 'container' command when runtime is apple."""
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/container' if cmd == 'container' else None
        vm = VMManager(test_workspace, test_config, container_dir=tmp_path / 'session', mounts=[_mount(test_workspace)])

    with patch('vibedom.vm.VMManager._apple_host_ip', return_value='192.168.64.1'):
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
            with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
                mock_proxy = MagicMock()
                mock_proxy.start.return_value = 54321
                mock_proxy.ca_cert_path = None
                mock_proxy_cls.return_value = mock_proxy
                with patch('shutil.copy'):
                    try:
                        vm.start()
                    except RuntimeError:
                        pass

            calls = mock_run.call_args_list
            run_call = next(c for c in calls if 'run' in c[0][0])
            assert run_call[0][0][0] == 'container'
            assert '--detach' in run_call[0][0]
            assert '--privileged' not in run_call[0][0]


def test_start_uses_docker_runtime(test_workspace, test_config, tmp_path):
    """start() should use 'docker' command when runtime is docker."""
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/docker' if cmd == 'docker' else None
        vm = VMManager(test_workspace, test_config, container_dir=tmp_path / 'session', mounts=[_mount(test_workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
            mock_proxy = MagicMock()
            mock_proxy.start.return_value = 54321
            mock_proxy.ca_cert_path = None
            mock_proxy_cls.return_value = mock_proxy
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

        calls = mock_run.call_args_list
        run_call = next(c for c in calls if 'run' in c[0][0])
        assert run_call[0][0][0] == 'docker'
        assert '-d' in run_call[0][0]
        assert '--privileged' not in run_call[0][0]


def test_start_sets_ssh_auth_sock_env(test_workspace, test_config, tmp_path):
    """start() should set SSH_AUTH_SOCK as a container env var so every exec
    session inherits it — not just login shells that source /etc/profile.d.

    Regression: the deploy-key agent socket was only exported via
    /etc/profile.d/ssh-agent.sh, so non-login / non-interactive shells (the
    ephemeral 'attach' shell, agent-run commands, scripts) couldn't reach the
    agent and git fell back to prompting for credentials.
    """
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/docker' if cmd == 'docker' else None
        vm = VMManager(test_workspace, test_config, container_dir=tmp_path / 'session', mounts=[_mount(test_workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
            mock_proxy = MagicMock()
            mock_proxy.start.return_value = 54321
            mock_proxy.ca_cert_path = None
            mock_proxy_cls.return_value = mock_proxy
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

        calls = mock_run.call_args_list
        run_call = next(c for c in calls if 'run' in c[0][0])
        cmd = run_call[0][0]
        # The -e flag and its value must appear as adjacent argv entries
        assert 'SSH_AUTH_SOCK=/tmp/ssh-agent.sock' in cmd
        idx = cmd.index('SSH_AUTH_SOCK=/tmp/ssh-agent.sock')
        assert cmd[idx - 1] == '-e'


def test_stop_uses_apple_commands(test_workspace, test_config):
    """stop() should use 'container stop' + 'container delete' for apple runtime."""
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/container' if cmd == 'container' else None
        vm = VMManager(test_workspace, test_config, mounts=[_mount(test_workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        vm.stop()

        calls = [c[0][0] for c in mock_run.call_args_list]
        assert calls[0][:2] == ['container', 'stop']
        assert calls[1][:2] == ['container', 'delete']


def test_stop_uses_docker_command(test_workspace, test_config):
    """stop() should use 'docker rm -f' for docker runtime."""
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/docker' if cmd == 'docker' else None
        vm = VMManager(test_workspace, test_config, mounts=[_mount(test_workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        vm.stop()

        calls = [c[0][0] for c in mock_run.call_args_list]
        assert calls[0] == ['docker', 'rm', '-f', vm.container_name]


def test_exec_uses_detected_runtime(test_workspace, test_config):
    """exec() should use detected runtime command."""
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/container' if cmd == 'container' else None
        vm = VMManager(test_workspace, test_config, mounts=[_mount(test_workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='hello', stderr=''
        )
        vm.exec(['echo', 'hello'])

        call_args = mock_run.call_args[0][0]
        assert call_args[:2] == ['container', 'exec']


def test_start_mounts_claude_volume(test_workspace, test_config, tmp_path):
    """start() should mount vibedom-claude-config volume for Claude persistence."""
    log_dir = tmp_path / 'session'
    log_dir.mkdir()

    with patch('shutil.which', return_value='/usr/bin/docker'):
        vm = VMManager(test_workspace, test_config, container_dir=log_dir, mounts=[_mount(test_workspace)])

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            with patch('shutil.copy'):
                with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
                    mock_proxy = MagicMock()
                    mock_proxy.start.return_value = 54321
                    mock_proxy.ca_cert_path = None
                    mock_proxy_cls.return_value = mock_proxy
                    try:
                        vm.start()
                    except RuntimeError:
                        pass  # May fail on readiness check, that's ok

            # Find the 'run' call
            calls = mock_run.call_args_list
            run_call = next(c for c in calls if 'run' in c[0][0])
            cmd = run_call[0][0]

            # Check that Claude config volume is mounted
            assert '-v' in cmd
            volume_mount = 'vibedom-claude-config:/root/.claude'
            assert volume_mount in cmd, f"Claude config volume mount '{volume_mount}' not found in command"


def test_start_skips_claude_mounts_if_not_exists(test_workspace, test_config, tmp_path):
    """start() should not fail if ~/.claude doesn't exist."""
    log_dir = tmp_path / 'session'
    log_dir.mkdir()

    # No .claude directory exists
    with patch('vibedom.vm.Path.home', return_value=tmp_path):
        with patch('shutil.which', return_value='/usr/bin/docker'):
            vm = VMManager(test_workspace, test_config, container_dir=log_dir, mounts=[_mount(test_workspace)])

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            with patch('shutil.copy'):
                with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
                    mock_proxy = MagicMock()
                    mock_proxy.start.return_value = 54321
                    mock_proxy.ca_cert_path = None
                    mock_proxy_cls.return_value = mock_proxy
                    try:
                        vm.start()
                    except RuntimeError:
                        pass

            # Should still succeed, just without Claude mounts
            assert mock_run.called


def test_vm_start_uses_host_proxy(tmp_path):
    """VMManager.start() should start ProxyManager and pass port to container."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    log_dir = tmp_path / 'session'
    log_dir.mkdir()

    vm = VMManager(workspace, config_dir, container_dir=log_dir, runtime='docker', mounts=[_mount(workspace)])

    with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.start.return_value = 54321
        mock_proxy.ca_cert_path = tmp_path / 'cert.pem'
        mock_proxy_cls.return_value = mock_proxy

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

        assert mock_proxy.start.called
        run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
        assert run_calls, "Expected a 'docker run' call"
        cmd = ' '.join(run_calls[0][0][0])
        assert 'host.docker.internal' in cmd
        assert '54321' in cmd


def test_vm_start_with_project_network(tmp_path):
    """VMManager.start() should add --network flag when network specified."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='docker', network='wapi_shared', mounts=[_mount(workspace)])

    with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.start.return_value = 54321
        mock_proxy.ca_cert_path = None
        mock_proxy_cls.return_value = mock_proxy

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

        run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
        assert run_calls, "Expected a 'docker run' call"
        cmd = ' '.join(run_calls[0][0][0])
        assert '--network' in cmd
        assert 'wapi_shared' in cmd


def test_vm_start_network_ignored_with_apple_runtime(tmp_path):
    """VMManager.start() should warn and skip --network when runtime is apple."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='apple', network='myproject_default', mounts=[_mount(workspace)])

    with patch('vibedom.vm.VMManager._apple_host_ip', return_value='192.168.64.1'):
        with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
            mock_proxy = MagicMock()
            mock_proxy.start.return_value = 54321
            mock_proxy.ca_cert_path = None
            mock_proxy_cls.return_value = mock_proxy

            with patch('subprocess.run') as mock_run:
                mock_run.return_value = MagicMock(returncode=0)
                with patch('shutil.copy'):
                    import io
                    with patch('vibedom.vm.sys.stderr', new_callable=io.StringIO) as mock_stderr:
                        try:
                            vm.start()
                        except RuntimeError:
                            pass
                        warning = mock_stderr.getvalue()

    assert 'network' in warning.lower()
    assert 'apple' in warning.lower() or 'not supported' in warning.lower()
    run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
    assert run_calls
    cmd = ' '.join(run_calls[0][0][0])
    assert '--network' not in cmd


def test_vm_stop_stops_proxy(tmp_path):
    """VMManager.stop() should stop the ProxyManager."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='docker', mounts=[_mount(workspace)])

    mock_proxy = MagicMock()
    vm._proxy = mock_proxy

    with patch('subprocess.run', return_value=MagicMock(returncode=0)):
        vm.stop()

    assert mock_proxy.stop.called


def test_vm_start_adds_host_aliases_for_docker(tmp_path):
    """start() should add --add-host flags for each host_alias when runtime is docker."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='docker', host_aliases={'wapi-redis': 'host', 'custom-svc': '10.0.0.5'}, mounts=[_mount(workspace)])

    with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.start.return_value = 54321
        mock_proxy.ca_cert_path = None
        mock_proxy_cls.return_value = mock_proxy

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

    run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
    cmd = run_calls[0][0][0]
    cmd_str = ' '.join(cmd)
    assert '--add-host' in cmd_str
    assert 'wapi-redis:host.docker.internal' in cmd_str
    assert 'custom-svc:10.0.0.5' in cmd_str


def test_vm_start_adds_host_aliases_env_for_apple(tmp_path):
    """start() should set VIBEDOM_HOST_ALIASES env var for apple/container runtime."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='apple', host_aliases={'wapi-redis': 'host', 'wapi-mysql': 'host'}, mounts=[_mount(workspace)])

    with patch('vibedom.vm.VMManager._apple_host_ip', return_value='192.168.64.1'):
        with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
            mock_proxy = MagicMock()
            mock_proxy.start.return_value = 54321
            mock_proxy.ca_cert_path = None
            mock_proxy_cls.return_value = mock_proxy

            with patch('subprocess.run') as mock_run:
                mock_run.return_value = MagicMock(returncode=0)
                with patch('shutil.copy'):
                    try:
                        vm.start()
                    except RuntimeError:
                        pass

    run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
    cmd = run_calls[0][0][0]
    # Find the VIBEDOM_HOST_ALIASES value
    aliases_value = None
    for i, arg in enumerate(cmd):
        if arg == '-e' and i + 1 < len(cmd) and cmd[i + 1].startswith('VIBEDOM_HOST_ALIASES='):
            aliases_value = cmd[i + 1][len('VIBEDOM_HOST_ALIASES='):]
            break
    assert aliases_value is not None, "VIBEDOM_HOST_ALIASES env var not found in command"
    aliases = dict(pair.split('=', 1) for pair in aliases_value.split(','))
    assert aliases.get('wapi-redis') == '192.168.64.1'
    assert aliases.get('wapi-mysql') == '192.168.64.1'


def test_vm_start_passes_extra_env_vars(tmp_path):
    """start() should pass each extra_env entry as a -e KEY=VALUE flag."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    with patch('vibedom.vm.shutil.which', return_value='/usr/bin/docker'):
        vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='docker', extra_env={'DB_PORT': 1234, 'DB_HOST': 'host.docker.internal'}, mounts=[_mount(workspace)])

    with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.start.return_value = 54321
        mock_proxy.ca_cert_path = None
        mock_proxy_cls.return_value = mock_proxy

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

    run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
    cmd = run_calls[0][0][0]
    # Collect all -e values
    env_flags = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '-e' and i + 1 < len(cmd)]
    assert 'DB_PORT=1234' in env_flags
    assert 'DB_HOST=host.docker.internal' in env_flags


def test_vm_start_extra_env_does_not_override_proxy_vars(tmp_path):
    """start() should not let extra_env clobber the reserved proxy/CA env vars."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    with patch('vibedom.vm.shutil.which', return_value='/usr/bin/docker'):
        vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='docker', extra_env={'HTTP_PROXY': 'http://evil:9999'}, mounts=[_mount(workspace)])

    with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.start.return_value = 54321
        mock_proxy.ca_cert_path = None
        mock_proxy_cls.return_value = mock_proxy

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

    run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
    cmd = run_calls[0][0][0]
    env_flags = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '-e' and i + 1 < len(cmd)]
    assert 'HTTP_PROXY=http://evil:9999' not in env_flags
    assert 'HTTP_PROXY=http://host.docker.internal:54321' in env_flags


HOST_GIT_EMAIL = 'jane' + '@' + 'example.com'


def test_host_git_identity_reads_global_config(tmp_path):
    """_host_git_identity() should read the host's GLOBAL git identity, not a per-repo override."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    with patch('vibedom.vm.shutil.which', return_value='/usr/bin/docker'):
        vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    def fake_run(cmd, *a, **k):
        if cmd[-1] == 'user.name':
            return MagicMock(returncode=0, stdout='Jane Dev\n')
        if cmd[-1] == 'user.email':
            return MagicMock(returncode=0, stdout=HOST_GIT_EMAIL + '\n')
        return MagicMock(returncode=1, stdout='')

    with patch('subprocess.run', side_effect=fake_run) as mock_run:
        name, email = vm._host_git_identity()
    assert name == 'Jane Dev'
    assert email == HOST_GIT_EMAIL
    # Must query global scope explicitly, never the workspace-local config.
    for call in mock_run.call_args_list:
        cmd = call[0][0]
        assert '--global' in cmd, f"expected --global in {cmd}"
        assert '-C' not in cmd, f"unexpected workspace-scoped read in {cmd}"


def test_host_git_identity_returns_none_when_unset(tmp_path):
    """_host_git_identity() should return (None, None) when git reports no identity."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    with patch('vibedom.vm.shutil.which', return_value='/usr/bin/docker'):
        vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    with patch('subprocess.run', return_value=MagicMock(returncode=1, stdout='')):
        name, email = vm._host_git_identity()
    assert name is None
    assert email is None


def _git_identity_side_effect(name, email):
    """subprocess.run stub: answer git-config identity reads, succeed for everything else."""
    def fake_run(cmd, *a, **k):
        if cmd[:3] == ['git', 'config', '--global'] and cmd[-1] == 'user.name':
            return MagicMock(returncode=(0 if name else 1), stdout=(f'{name}\n' if name else ''))
        if cmd[:3] == ['git', 'config', '--global'] and cmd[-1] == 'user.email':
            return MagicMock(returncode=(0 if email else 1), stdout=(f'{email}\n' if email else ''))
        return MagicMock(returncode=0, stdout='')
    return fake_run


def _env_flags(cmd):
    return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '-e' and i + 1 < len(cmd)]


def test_vm_start_injects_host_git_identity(tmp_path):
    """start() should inject VIBEDOM_GIT_NAME/EMAIL when the host has an identity."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    with patch('vibedom.vm.shutil.which', return_value='/usr/bin/docker'):
        vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='docker', mounts=[_mount(workspace)])

    with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.start.return_value = 54321
        mock_proxy.ca_cert_path = None
        mock_proxy_cls.return_value = mock_proxy
        with patch('subprocess.run', side_effect=_git_identity_side_effect('Jane Dev', HOST_GIT_EMAIL)) as mock_run:
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

    run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
    cmd = run_calls[0][0][0]
    env_flags = _env_flags(cmd)
    assert 'VIBEDOM_GIT_NAME=Jane Dev' in env_flags
    assert f'VIBEDOM_GIT_EMAIL={HOST_GIT_EMAIL}' in env_flags


def test_vm_start_omits_git_identity_when_host_has_none(tmp_path):
    """start() should not inject VIBEDOM_GIT_* when the host has no git identity."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    with patch('vibedom.vm.shutil.which', return_value='/usr/bin/docker'):
        vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='docker', mounts=[_mount(workspace)])

    with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.start.return_value = 54321
        mock_proxy.ca_cert_path = None
        mock_proxy_cls.return_value = mock_proxy
        with patch('subprocess.run', side_effect=_git_identity_side_effect(None, None)) as mock_run:
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

    run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
    cmd = run_calls[0][0][0]
    env_flags = _env_flags(cmd)
    assert not any(f.startswith('VIBEDOM_GIT_NAME=') for f in env_flags)
    assert not any(f.startswith('VIBEDOM_GIT_EMAIL=') for f in env_flags)


def test_vm_start_no_host_aliases_adds_no_add_host(tmp_path):
    """start() should not add --add-host flags when host_aliases is empty."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', container_dir=tmp_path / 'session', runtime='docker', mounts=[_mount(workspace)])

    with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
        mock_proxy = MagicMock()
        mock_proxy.start.return_value = 54321
        mock_proxy.ca_cert_path = None
        mock_proxy_cls.return_value = mock_proxy

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

    run_calls = [c for c in mock_run.call_args_list if 'run' in c[0][0]]
    cmd = run_calls[0][0][0]
    # host.docker.internal is added for Docker by default, but no extra --add-host entries
    add_host_entries = [cmd[i + 1] for i, a in enumerate(cmd) if a == '--add-host']
    non_default = [e for e in add_host_entries if not e.startswith('host.docker.internal')]
    assert non_default == []


# --- Persistent container lifecycle tests ---

def test_vm_exists_returns_true_when_container_present(tmp_path):
    """exists() should return True when docker inspect succeeds."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        assert vm.exists() is True

    call_args = mock_run.call_args[0][0]
    assert 'inspect' in call_args


def test_vm_exists_returns_false_when_container_absent(tmp_path):
    """exists() should return False when docker inspect fails."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=1)
        assert vm.exists() is False


def test_vm_is_running_returns_true_when_running(tmp_path):
    """is_running() should return True when container is in running state."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout='running\n')
        assert vm.is_running() is True


def test_vm_is_running_returns_false_when_stopped(tmp_path):
    """is_running() should return False when container is stopped or absent."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout='exited\n')
        assert vm.is_running() is False


def test_vm_is_running_returns_false_when_inspect_fails(tmp_path):
    """is_running() should return False when inspect fails (container doesn't exist)."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=1, stdout='')
        assert vm.is_running() is False


def test_vm_pause_stops_without_removing_docker(tmp_path):
    """pause() should call 'docker stop' but NOT 'docker rm'."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        vm.pause()

    calls = [c[0][0] for c in mock_run.call_args_list]
    assert any(c[:2] == ['docker', 'stop'] for c in calls)
    assert not any('rm' in c for c in calls)


def test_vm_pause_stops_without_removing_apple(tmp_path):
    """pause() should call 'container stop' but NOT 'container delete' for apple runtime."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', runtime='apple', mounts=[_mount(workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        vm.pause()

    calls = [c[0][0] for c in mock_run.call_args_list]
    assert any(c[:2] == ['container', 'stop'] for c in calls)
    assert not any('delete' in c for c in calls)


def test_vm_restart_starts_stopped_container(tmp_path):
    """restart() should call 'docker start' and wait for readiness."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    vm = VMManager(workspace, tmp_path / 'config', runtime='docker', mounts=[_mount(workspace)])

    # First call (docker start) succeeds, second call (docker exec test) succeeds
    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        vm.restart()

    calls = [c[0][0] for c in mock_run.call_args_list]
    assert any(c[:2] == ['docker', 'start'] for c in calls)


def _run_argv(mock_run):
    """Extract the container-runtime 'run' argv from a patched subprocess.run."""
    return next(c[0][0] for c in mock_run.call_args_list if 'run' in c[0][0])


def test_start_bind_mounts_each_mount_at_work_name(test_config, tmp_path):
    """start() bind-mounts each Mount at /work/<name>, honouring ro, and emits no
    workspace/repo/session mounts and no VIBEDOM_LIVE flag."""
    www = tmp_path / 'www'
    www.mkdir()
    shared = tmp_path / 'shared'
    shared.mkdir()
    mounts = [
        Mount(host_path=www, name='www', read_only=False),
        Mount(host_path=shared, name='shared', read_only=True),
    ]
    with patch('shutil.which') as mock_which:
        mock_which.side_effect = lambda cmd: '/usr/local/bin/docker' if cmd == 'docker' else None
        vm = VMManager(www, test_config, container_dir=tmp_path / 'cdir', mounts=mounts)

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        with patch('vibedom.vm.ProxyManager') as mock_proxy_cls:
            mock_proxy = MagicMock()
            mock_proxy.start.return_value = 54321
            mock_proxy.ca_cert_path = None
            mock_proxy_cls.return_value = mock_proxy
            with patch('shutil.copy'):
                try:
                    vm.start()
                except RuntimeError:
                    pass

    cmd = _run_argv(mock_run)
    assert f'{www}:/work/www' in cmd
    assert f'{shared}:/work/shared:ro' in cmd
    assert 'VIBEDOM_LIVE=1' not in cmd
    assert not any('/mnt/workspace' in a for a in cmd)
    assert not any('/mnt/session' in a for a in cmd)
    assert not any(a.endswith(':/work/repo') for a in cmd)
    volumes = [cmd[i + 1] for i, a in enumerate(cmd) if a == '-v']
    assert len(volumes) == 4  # config, www, shared, claude config


def test_vm_start_requires_mounts_but_lifecycle_does_not(test_workspace, test_config, tmp_path):
    """down/destroy build a VMManager without mounts just to stop/remove the
    container; only start() needs the mount list."""
    with patch('shutil.which', return_value='/usr/local/bin/docker'):
        vm = VMManager(test_workspace, test_config, container_dir=tmp_path / 'c')
    with patch('subprocess.run') as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        vm.pause()
        vm.stop()
        with patch('shutil.copy'):
            with pytest.raises(ValueError, match='at least one mount'):
                vm.start()
    assert not any(a == 'run' for c in mock_run.call_args_list for a in c.args[0])


def test_vm_rejects_session_dir_kwarg(test_workspace, test_config, tmp_path):
    with patch('shutil.which', return_value='/usr/local/bin/docker'):
        with pytest.raises(TypeError):
            VMManager(test_workspace, test_config, log_dir=tmp_path, mounts=[_mount(test_workspace)])


# --- apple/container inspect status parsing (shape changed in apple/container 1.4.x) ---

APPLE_INSPECT_LEGACY = '[{"configuration": {"id": "vibedom-myapp"}, "status": "running", "networks": []}]'
APPLE_INSPECT_V14 = (
    '[{"id": "vibedom-myapp", "configuration": {"id": "vibedom-myapp"}, '
    '"status": {"state": "running", "networks": [], "startedDate": "2026-09-16T10:00:00Z"}}]'
)
APPLE_INSPECT_V14_STOPPED = (
    '[{"id": "vibedom-myapp", "configuration": {"id": "vibedom-myapp"}, '
    '"status": {"state": "stopped", "networks": []}}]'
)


def test_parse_apple_inspect_status_legacy_string():
    from vibedom.vm import parse_apple_inspect_status
    assert parse_apple_inspect_status(APPLE_INSPECT_LEGACY) == 'running'


def test_parse_apple_inspect_status_v14_object():
    from vibedom.vm import parse_apple_inspect_status
    assert parse_apple_inspect_status(APPLE_INSPECT_V14) == 'running'
    assert parse_apple_inspect_status(APPLE_INSPECT_V14_STOPPED) == 'stopped'


def test_parse_apple_inspect_status_empty_or_invalid():
    from vibedom.vm import parse_apple_inspect_status
    assert parse_apple_inspect_status('[]') is None
    assert parse_apple_inspect_status('not json') is None
    assert parse_apple_inspect_status('[{"status": {"unexpected": 1}}]') is None


def test_vm_is_running_apple_v14_status_object(tmp_path):
    """is_running() must read status.state when apple/container returns a status object."""
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    with patch('shutil.which', return_value='/usr/local/bin/container'):
        vm = VMManager(workspace, tmp_path / 'config', runtime='apple', mounts=[_mount(workspace)])

    with patch('subprocess.run') as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout=APPLE_INSPECT_V14)
        assert vm.is_running() is True
        mock_run.return_value = MagicMock(returncode=0, stdout=APPLE_INSPECT_V14_STOPPED)
        assert vm.is_running() is False
        mock_run.return_value = MagicMock(returncode=0, stdout=APPLE_INSPECT_LEGACY)
        assert vm.is_running() is True


def _build_vm(workspace, config_dir, base_image):
    with patch('shutil.which', return_value='/usr/bin/docker'):
        return VMManager(workspace, config_dir, runtime='docker',
                         base_image=base_image, mounts=[_mount(workspace)])


def _build_calls(mock_run):
    return [c.args[0] for c in mock_run.call_args_list if c.args[0][1] == 'build']


def test_image_name_builds_dockerfile_dir_then_layer(test_workspace, test_config):
    """A ./dir base_image builds <dir>/Dockerfile, then the vibedom layer FROM it."""
    test_workspace = test_workspace.resolve()  # macOS /var -> /private/var
    docker_dir = test_workspace / 'docker'
    docker_dir.mkdir()
    (docker_dir / 'Dockerfile').write_text('FROM debian:bookworm\n')
    vm = _build_vm(test_workspace, test_config, './docker')

    with patch('vibedom.vm.subprocess.run') as mock_run:
        image = vm._image_name()

    base_tag = 'vibedom-base-vibedom-workspace:latest'
    base_build, layer_build = _build_calls(mock_run)
    assert base_build == ['docker', 'build', '-t', base_tag,
                          '-f', str(docker_dir / 'Dockerfile'), str(docker_dir)]
    assert f'BASE_IMAGE={base_tag}' in layer_build
    assert image == 'vibedom-project-vibedom-workspace:latest'


def test_image_name_dockerfile_file_uses_parent_as_context(test_workspace, test_config):
    """A path to a file builds that file with its parent directory as context."""
    test_workspace = test_workspace.resolve()  # macOS /var -> /private/var
    dockerfile = test_workspace / 'dev.Dockerfile'
    dockerfile.write_text('FROM alpine\n')
    vm = _build_vm(test_workspace, test_config, './dev.Dockerfile')

    with patch('vibedom.vm.subprocess.run') as mock_run:
        vm._image_name()

    base_build = _build_calls(mock_run)[0]
    assert base_build[-3:] == ['-f', str(dockerfile), str(test_workspace)]


def test_image_name_relative_path_resolves_against_workspace(test_workspace, test_config, monkeypatch, tmp_path):
    """Relative paths resolve against the vibedom.yml folder, not the cwd."""
    test_workspace = test_workspace.resolve()  # macOS /var -> /private/var
    (test_workspace / 'Dockerfile').write_text('FROM alpine\n')
    monkeypatch.chdir(tmp_path)
    vm = _build_vm(test_workspace, test_config, './')

    with patch('vibedom.vm.subprocess.run') as mock_run:
        vm._image_name()

    assert _build_calls(mock_run)[0][-1] == str(test_workspace)


def test_image_name_expands_home_in_dockerfile_path(test_workspace, test_config, monkeypatch):
    """A ~ path is expanded to the user's home directory."""
    test_workspace = test_workspace.resolve()  # macOS /var -> /private/var
    monkeypatch.setenv('HOME', str(test_workspace))
    (test_workspace / 'Dockerfile').write_text('FROM alpine\n')
    vm = _build_vm(test_workspace, test_config, '~/Dockerfile')

    with patch('vibedom.vm.subprocess.run') as mock_run:
        vm._image_name()

    assert _build_calls(mock_run)[0][-3:] == [
        '-f', str(test_workspace / 'Dockerfile'), str(test_workspace)]


@pytest.mark.parametrize('image', ['php:8.3', 'library/php:8', 'ghcr.io/org/app:dev'])
def test_image_name_image_reference_skips_dockerfile_build(test_workspace, test_config, image):
    """Image references (even with '/') are used directly as the layer's FROM."""
    vm = _build_vm(test_workspace, test_config, image)

    with patch('vibedom.vm.subprocess.run') as mock_run:
        vm._image_name()

    (layer_build,) = _build_calls(mock_run)
    assert f'BASE_IMAGE={image}' in layer_build


def test_image_name_missing_dockerfile_path_raises(test_workspace, test_config):
    """A path that doesn't exist fails with the resolved path in the message."""
    test_workspace = test_workspace.resolve()  # macOS /var -> /private/var
    vm = _build_vm(test_workspace, test_config, './nope')

    with patch('vibedom.vm.subprocess.run') as mock_run, \
            pytest.raises(RuntimeError, match=str(test_workspace / 'nope')):
        vm._image_name()
    mock_run.assert_not_called()


def test_image_name_dir_without_dockerfile_raises(test_workspace, test_config):
    """A directory with no Dockerfile fails, naming the expected file."""
    test_workspace = test_workspace.resolve()  # macOS /var -> /private/var
    (test_workspace / 'docker').mkdir()
    vm = _build_vm(test_workspace, test_config, './docker')

    with patch('vibedom.vm.subprocess.run') as mock_run, \
            pytest.raises(RuntimeError, match=str(test_workspace / 'docker' / 'Dockerfile')):
        vm._image_name()
    mock_run.assert_not_called()


# --- apple/container host IP resolution ---

def _apple_vm(tmp_path):
    workspace = tmp_path / 'myapp'
    workspace.mkdir()
    with patch('shutil.which', return_value='/usr/local/bin/container'):
        return VMManager(workspace, tmp_path / 'config', runtime='apple', mounts=[_mount(workspace)])


def test_apple_host_ip_reads_default_network_gateway(tmp_path):
    """On macOS 26, the gateway comes from `container network inspect default`."""
    vm = _apple_vm(tmp_path)
    inspect_json = '[{"status": {"ipv4Gateway": "192.168.65.1"}}]'
    with patch('subprocess.run', return_value=MagicMock(returncode=0, stdout=inspect_json)) as mock_run:
        assert vm._apple_host_ip() == '192.168.65.1'
    assert mock_run.call_args[0][0] == ['container', 'network', 'inspect', 'default']


def test_apple_host_ip_falls_back_when_network_command_missing(tmp_path):
    """On macOS 15 there is no `container network` command; use vmnet's default gateway."""
    vm = _apple_vm(tmp_path)
    with patch('subprocess.run', return_value=MagicMock(returncode=64, stdout='', stderr='Error: unknown subcommand')):
        assert vm._apple_host_ip() == '192.168.64.1'


def test_apple_host_ip_falls_back_on_unexpected_output(tmp_path):
    """Unparseable inspect output should fall back rather than crash `vibedom up`."""
    vm = _apple_vm(tmp_path)
    with patch('subprocess.run', return_value=MagicMock(returncode=0, stdout='[]')):
        assert vm._apple_host_ip() == '192.168.64.1'
