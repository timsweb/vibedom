"""VM lifecycle management."""

import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from vibedom.proxy import ProxyManager

# A base_image starting with one of these is a Dockerfile path, not an image
# reference (image references can contain '/' but never start with these).
DOCKERFILE_PATH_PREFIXES = ('./', '../', '/', '~')

# vmnet's default gateway (192.168.64.0/24). Used on macOS 15, where apple/container
# has no `container network` command to look it up.
APPLE_DEFAULT_GATEWAY = '192.168.64.1'


def parse_apple_inspect_status(stdout: str) -> Optional[str]:
    """Extract the runtime state string from ``container inspect`` JSON output.

    apple/container <1.4 returned ``[{"status": "running", ...}]``; 1.4+ nests it as
    ``[{"status": {"state": "running", ...}, ...}]``. Both shapes are accepted.

    Returns None when the output is empty, not JSON, or has no recognisable status.

    Example:
        >>> parse_apple_inspect_status('[{"status": {"state": "running"}}]')
        'running'
    """
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(data, list):
        if not data:
            return None
        data = data[0]
    if not isinstance(data, dict):
        return None
    status = data.get('status')
    if isinstance(status, dict):
        status = status.get('state')
    return status if isinstance(status, str) else None


class VMManager:
    """Manages VM instances for sandbox sessions."""

    def __init__(self, workspace: Path, config_dir: Path,
                 runtime: Optional[str] = None, network: Optional[str] = None,
                 base_image: Optional[str] = None,
                 host_aliases: Optional[dict] = None,
                 container_dir: Optional[Path] = None,
                 memory: Optional[str] = None,
                 mounts: Optional[list] = None,
                 extra_env: Optional[dict] = None):
        """Initialize VM manager.

        Args:
            workspace: Directory passed to `vibedom up`; names the container.
            config_dir: ~/.vibedom (mounted read-only at /mnt/config).
            runtime: 'docker', 'apple', or None to auto-detect.
            network: Docker network to join (ignored on apple/container).
            base_image: Project base image; the vibedom layer is built on top.
            host_aliases: {hostname: ip|'host'} resolved inside the container.
            container_dir: ~/.vibedom/containers/<name>; proxy logs live here.
            memory: Memory limit (apple/container defaults to 4g).
            mounts: List of Mount(host_path, name, read_only), each bind-mounted
                at /work/<name>. Required by start(); pause()/restart()/stop()/
                exists()/is_running() only need the container name.
            extra_env: Extra env vars from vibedom.yml `env:`.
        """
        self.workspace = workspace.resolve()
        self.config_dir = config_dir.resolve()
        self.container_dir = container_dir.resolve() if container_dir else None
        self.container_name = f'vibedom-{workspace.name}'
        self.runtime, self.runtime_cmd = self._detect_runtime(runtime)
        self.memory = memory
        self.mounts = list(mounts or [])
        self.network = network
        self.base_image = base_image
        self.host_aliases = host_aliases or {}
        self.extra_env = extra_env or {}
        self._proxy: Optional[ProxyManager] = None

    # Env vars vibedom controls itself — project 'env:' must not override these.
    RESERVED_ENV = frozenset({
        'HOST_IP', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY',
        'http_proxy', 'https_proxy', 'no_proxy',
        'REQUESTS_CA_BUNDLE', 'SSL_CERT_FILE', 'CURL_CA_BUNDLE',
        'NODE_EXTRA_CA_CERTS', 'SSH_AUTH_SOCK', 'VIBEDOM_HOST_ALIASES',
        'VIBEDOM_GIT_NAME', 'VIBEDOM_GIT_EMAIL',
    })

    def _host_git_identity(self) -> tuple[Optional[str], Optional[str]]:
        """Read the host's global git author identity.

        Runs ``git config --global user.{name,email}`` — the machine-wide identity
        the user commits as, mirrored into the container's global config by
        startup.sh. Per-repo (local) overrides are intentionally not consulted.
        Returns ``(name, email)``; either element is None if unset or git is
        unavailable.
        """
        def read(key: str) -> Optional[str]:
            try:
                result = subprocess.run(
                    ['git', 'config', '--global', key],
                    capture_output=True, text=True, check=False,
                )
            except FileNotFoundError:
                return None
            if result.returncode != 0:
                return None
            return (result.stdout or '').strip() or None

        return read('user.name'), read('user.email')

    @staticmethod
    def _detect_runtime(runtime: Optional[str] = None) -> tuple[str, str]:
        """Detect available container runtime or use specified one.

        Args:
            runtime: Explicit runtime ('docker' or 'apple'), or None for auto-detect

        Returns:
            Tuple of (runtime_name, command) — e.g. ('apple', 'container')
        """
        if runtime == 'docker':
            if not shutil.which('docker'):
                raise RuntimeError("Docker runtime requested but not found on system.")
            return 'docker', 'docker'
        if runtime == 'apple':
            if not shutil.which('container'):
                raise RuntimeError("apple/container runtime requested but not found on system.")
            return 'apple', 'container'

        # Auto-detect: apple/container preferred (hardware VM isolation); Docker is fallback
        if shutil.which('container'):
            return 'apple', 'container'
        if shutil.which('docker'):
            return 'docker', 'docker'
        raise RuntimeError(
            "No container runtime found. Install Docker or apple/container (experimental, macOS 26+)."
        )

    @staticmethod
    def image_exists(runtime_cmd: str) -> bool:
        """Check whether the vibedom-alpine image has been built."""
        result = subprocess.run(
            [runtime_cmd, 'image', 'inspect', 'vibedom-alpine:latest'],
            capture_output=True
        )
        return result.returncode == 0

    @staticmethod
    def _dockerfile_fingerprint() -> str:
        """Hash the Dockerfile and every build-context file it may embed.

        Any change to Dockerfile.alpine or files it COPYs (startup.sh,
        mitmproxy_addon.py, config assets) changes the fingerprint, which
        surfaces stale images to image_is_current().
        """
        container_dir = Path(__file__).parent / 'container'
        h = hashlib.sha256()
        for path in sorted(container_dir.rglob('*')):
            if not path.is_file():
                continue
            if any(part in {'__pycache__', '.cache'} for part in path.parts):
                continue
            rel = path.relative_to(container_dir).as_posix()
            h.update(rel.encode())
            h.update(b'\0')
            h.update(path.read_bytes())
            h.update(b'\0')
        return h.hexdigest()[:16]

    @staticmethod
    def image_is_current(runtime_cmd: str) -> bool:
        """True iff the built image's fingerprint label matches the current sources.

        A missing image, missing label, or mismatched label all count as stale — the
        caller should rebuild. apple/container and docker both expose labels via
        `image inspect`, but under slightly different JSON shapes; both are handled.
        """
        if not VMManager.image_exists(runtime_cmd):
            return False
        result = subprocess.run(
            [runtime_cmd, 'image', 'inspect', 'vibedom-alpine:latest'],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            return False
        try:
            data = json.loads(result.stdout)
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(data, list) or not data:
            return False
        entry = data[0]
        labels = None
        cfg = entry.get('Config') if isinstance(entry, dict) else None
        if isinstance(cfg, dict):
            labels = cfg.get('Labels')
        if labels is None and isinstance(entry, dict):
            # apple/container shape: {"config": {"labels": {...}}, ...}
            cfg2 = entry.get('config')
            if isinstance(cfg2, dict):
                labels = cfg2.get('labels') or cfg2.get('Labels')
        if not isinstance(labels, dict):
            return False
        return labels.get('vibedom.fingerprint') == VMManager._dockerfile_fingerprint()

    @staticmethod
    def build_image(runtime: Optional[str] = None) -> None:
        """Build the vibedom-alpine container image.

        Args:
            runtime: Container runtime ('docker' or 'apple'), or None for auto-detect
        """
        _, runtime_cmd = VMManager._detect_runtime(runtime)
        container_dir = Path(__file__).parent / 'container'
        dockerfile = container_dir / 'Dockerfile.alpine'

        if not dockerfile.exists():
            raise RuntimeError(f"Dockerfile not found at {dockerfile}")

        fingerprint = VMManager._dockerfile_fingerprint()
        subprocess.run(
            [runtime_cmd, 'build', '-t', 'vibedom-alpine:latest',
             '--label', f'vibedom.fingerprint={fingerprint}',
             '-f', str(dockerfile), str(container_dir)],
            check=True
        )

    def _image_name(self) -> str:
        """Return the image to run. Builds project layer if base_image set."""
        if not self.base_image:
            return 'vibedom-alpine:latest'
        base = self.base_image
        if base.startswith(DOCKERFILE_PATH_PREFIXES):
            base = f'vibedom-base-{self.container_name}:latest'
            self.build_dockerfile_image(self.base_image, base)
        tag = f'vibedom-project-{self.container_name}:latest'
        self.build_project_image(base, tag)
        return tag

    def build_dockerfile_image(self, path: str, tag: str) -> None:
        """Build a project's own Dockerfile as the base for the vibedom layer.

        ``path`` (from ``base_image:``) is resolved against the workspace, where
        vibedom.yml lives. A directory builds ``<dir>/Dockerfile`` with the
        directory as context; a file builds that file with its parent as context.

        Example:
            vm.build_dockerfile_image('./docker', 'vibedom-base-vibedom-myapp:latest')
        """
        resolved = (self.workspace / Path(path).expanduser()).resolve()
        if resolved.is_dir():
            context, dockerfile = resolved, resolved / 'Dockerfile'
        else:
            context, dockerfile = resolved.parent, resolved
        if not dockerfile.is_file():
            raise RuntimeError(
                f"base_image Dockerfile not found: {dockerfile} (from base_image: {path})"
            )
        subprocess.run(
            [self.runtime_cmd, 'build', '-t', tag,
             '-f', str(dockerfile), str(context)],
            check=True
        )

    def build_project_image(self, base_image: str, tag: str) -> None:
        """Build vibedom layer on top of a project base image."""
        container_dir = Path(__file__).parent / 'container'
        dockerfile = container_dir / 'Dockerfile.layer'
        subprocess.run(
            [
                self.runtime_cmd, 'build',
                '--build-arg', f'BASE_IMAGE={base_image}',
                '-t', tag,
                '-f', str(dockerfile),
                str(container_dir),
            ],
            check=True
        )

    def _apple_host_ip(self) -> str:
        """Return the host IP as seen from inside an apple/container container.

        apple/container doesn't support --add-host and doesn't inject host.docker.internal,
        so we resolve the host via the default network gateway.

        macOS 15 has no `container network` command (apple/container only registers it on
        macOS 26), so there we fall back to vmnet's documented default gateway.

        Example:
            >>> vm._apple_host_ip()
            '192.168.64.1'
        """
        result = subprocess.run(
            ['container', 'network', 'inspect', 'default'],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            try:
                return json.loads(result.stdout)[0]['status']['ipv4Gateway']
            except (json.JSONDecodeError, LookupError, TypeError):
                pass
        return APPLE_DEFAULT_GATEWAY

    def exists(self) -> bool:
        """Check whether the container exists (running or stopped)."""
        if self.runtime == 'apple':
            # apple/container inspect returns an empty array [] with exit code 0 for unknown
            # containers, so we must check the array is non-empty, not just the returncode.
            result = subprocess.run(
                [self.runtime_cmd, 'inspect', self.container_name],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                return False
            try:
                data = json.loads(result.stdout)
                return bool(data)
            except json.JSONDecodeError:
                return False
        else:
            result = subprocess.run(
                [self.runtime_cmd, 'inspect', '--format', '{{.State.Status}}', self.container_name],
                capture_output=True, text=True,
            )
            return result.returncode == 0

    def is_running(self) -> bool:
        """Check whether the container is currently running."""
        if self.runtime == 'apple':
            result = subprocess.run(
                [self.runtime_cmd, 'inspect', self.container_name],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                return False
            return parse_apple_inspect_status(result.stdout) == 'running'
        else:
            result = subprocess.run(
                [self.runtime_cmd, 'inspect', '--format', '{{.State.Status}}', self.container_name],
                capture_output=True, text=True,
            )
            return result.returncode == 0 and result.stdout.strip() == 'running'

    def pause(self) -> None:
        """Stop the container without removing it (preserves filesystem)."""
        try:
            subprocess.run(
                [self.runtime_cmd, 'stop', self.container_name],
                capture_output=True,
            )
        except FileNotFoundError:
            pass

    def restart(self) -> None:
        """Start a stopped container and wait for readiness."""
        try:
            subprocess.run(
                [self.runtime_cmd, 'start', self.container_name],
                check=True,
                capture_output=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            raise RuntimeError(
                f"Failed to restart container '{self.container_name}': {e}"
            ) from e

        # Wait for VM to be ready
        for _ in range(60):
            result = subprocess.run(
                [self.runtime_cmd, 'exec', self.container_name,
                 'test', '-f', '/tmp/.vm-ready'],
                capture_output=True,
                check=False,
            )
            if result.returncode == 0:
                return
            time.sleep(1)
        raise RuntimeError(
            f"VM '{self.container_name}' failed to become ready within 60 seconds"
        )

    def start(self) -> None:
        """Start the VM with workspace mounted."""
        # Stop existing container if any
        self.stop()

        # Copy gitleaks config for runtime DLP patterns
        gitleaks_src = Path(__file__).parent / 'config' / 'gitleaks.toml'
        gitleaks_dst = self.config_dir / 'gitleaks.toml'
        shutil.copy(gitleaks_src, gitleaks_dst)

        # Build image before starting proxy — mitmproxy interferes with apple/container
        # build-time network, so we build first while the network is clean.
        image = self._image_name()

        if not self.mounts:
            raise ValueError("VMManager.start() requires at least one mount")
        if self.container_dir is None:
            raise RuntimeError("container_dir must be set to start the VM")
        self._proxy = ProxyManager(log_dir=self.container_dir, config_dir=self.config_dir)
        proxy_port = self._proxy.start()

        # Ensure mitmproxy conf dir exists so the CA cert will be readable via /mnt/config mount
        conf_dir = self.config_dir / 'mitmproxy'
        conf_dir.mkdir(parents=True, exist_ok=True)

        detach_flag = '--detach' if self.runtime == 'apple' else '-d'
        # apple/container doesn't support --add-host and doesn't inject host.docker.internal,
        # so we use the default network gateway IP to reach the host proxy.
        proxy_host = self._apple_host_ip() if self.runtime == 'apple' else 'host.docker.internal'
        proxy_url = f'http://{proxy_host}:{proxy_port}'
        # CA bundle path inside the container (set by update-ca-certificates)
        ca_bundle = '/etc/ssl/certs/ca-certificates.crt'

        # apple/container defaults to 1GB which OOM-kills Claude Code; use 4g unless overridden
        memory_limit = self.memory or ('4g' if self.runtime == 'apple' else None)

        cmd = [
            self.runtime_cmd, 'run',
            detach_flag,
            '--name', self.container_name,
        ]
        if memory_limit:
            cmd += ['--memory', memory_limit]
        # Docker on Linux needs --add-host to resolve host.docker.internal;
        # apple/container doesn't support the flag (we use the gateway IP directly instead).
        if self.runtime != 'apple':
            cmd += ['--add-host', 'host.docker.internal:host-gateway']
        cmd += [
            # Host IP — lets apps inside the container reach host-bound services
            # (Docker Compose ports, etc.) without hardcoding an address.
            '-e', f'HOST_IP={proxy_host}',
            # Proxy environment variables
            '-e', f'HTTP_PROXY={proxy_url}',
            '-e', f'HTTPS_PROXY={proxy_url}',
            '-e', 'NO_PROXY=localhost,127.0.0.1,::1',
            '-e', f'http_proxy={proxy_url}',
            '-e', f'https_proxy={proxy_url}',
            '-e', 'no_proxy=localhost,127.0.0.1,::1',
            # CA bundle env vars — set here so docker exec sessions inherit them
            '-e', f'REQUESTS_CA_BUNDLE={ca_bundle}',
            '-e', f'SSL_CERT_FILE={ca_bundle}',
            '-e', f'CURL_CA_BUNDLE={ca_bundle}',
            '-e', f'NODE_EXTRA_CA_CERTS={ca_bundle}',
            # Deploy-key agent socket (fixed path from startup.sh). Set here so
            # EVERY exec session inherits it — not just login shells that source
            # /etc/profile.d. Otherwise non-login/non-interactive shells (the
            # 'attach' shell, agent-run commands) can't reach the SSH agent and
            # git falls back to prompting for credentials.
            '-e', 'SSH_AUTH_SOCK=/tmp/ssh-agent.sock',
            # Mounts
            '-v', f'{self.config_dir}:/mnt/config:ro',
        ]

        # Project mounts: each host dir bind-mounted live at /work/<name>.
        for m in self.mounts:
            spec = f'{m.host_path}:/work/{m.name}'
            if m.read_only:
                spec += ':ro'
            cmd += ['-v', spec]

        if self.network:
            if self.runtime == 'apple':
                print(
                    "Warning: vibedom.yml 'network:' is not supported with apple/container — "
                    "ignored. Connect to host services via host.docker.internal instead.",
                    file=sys.stderr,
                )
            else:
                cmd += ['--network', self.network]

        if self.host_aliases:
            if self.runtime == 'apple':
                # apple/container doesn't support --add-host; inject via env var handled in startup.sh
                aliases_str = ','.join(
                    f'{h}={proxy_host if ip == "host" else ip}'
                    for h, ip in self.host_aliases.items()
                )
                cmd += ['-e', f'VIBEDOM_HOST_ALIASES={aliases_str}']
            else:
                for hostname, ip in self.host_aliases.items():
                    resolved = proxy_host if ip == 'host' else ip
                    cmd += ['--add-host', f'{hostname}:{resolved}']

        # Lift the host's git identity into the container so agent commits are
        # authored as the user. startup.sh's ensure_git_identity prefers these
        # over the 'Vibedom Agent' default when set.
        git_name, git_email = self._host_git_identity()
        if git_name:
            cmd += ['-e', f'VIBEDOM_GIT_NAME={git_name}']
        if git_email:
            cmd += ['-e', f'VIBEDOM_GIT_EMAIL={git_email}']

        # Project-supplied env vars (vibedom.yml 'env:'). Reserved vibedom vars
        # are skipped so a project config can't disable the proxy or CA trust.
        for key, value in self.extra_env.items():
            if key in self.RESERVED_ENV:
                print(
                    f"Warning: vibedom.yml env '{key}' is reserved by vibedom — ignored.",
                    file=sys.stderr,
                )
                continue
            cmd += ['-e', f'{key}={value}']

        # Claude/OpenCode config - shared persistent volume across all workspaces.
        # apple/container doesn't support named volumes, so use a bind mount instead.
        if self.runtime == 'apple':
            claude_config_dir = Path.home() / '.vibedom' / 'claude-config'
            claude_config_dir.mkdir(parents=True, exist_ok=True)
            cmd += ['-v', f'{claude_config_dir}:/root/.claude']
        else:
            cmd += ['-v', 'vibedom-claude-config:/root/.claude']

        cmd.append(image)

        try:
            subprocess.run(cmd, check=True)
        except subprocess.CalledProcessError as e:
            self._proxy.stop()
            raise RuntimeError(
                f"Failed to start VM container '{self.container_name}': {e}"
            ) from e
        except FileNotFoundError:
            self._proxy.stop()
            raise RuntimeError(
                f"Container command '{self.runtime_cmd}' not found."
            ) from None

        # Wait for startup.sh to touch /tmp/.vm-ready
        for _ in range(60):
            result = subprocess.run(
                [self.runtime_cmd, 'exec', self.container_name,
                 'test', '-f', '/tmp/.vm-ready'],
                capture_output=True,
                check=False,
            )
            if result.returncode == 0:
                return
            time.sleep(1)
        raise RuntimeError(
            f"VM '{self.container_name}' failed to become ready within 60 seconds"
        )

    def stop(self) -> None:
        """Stop and remove the VM."""
        try:
            if self.runtime == 'apple':
                subprocess.run(
                    [self.runtime_cmd, 'stop', self.container_name],
                    capture_output=True,
                )
                subprocess.run(
                    [self.runtime_cmd, 'delete', '--force', self.container_name],
                    capture_output=True,
                )
            else:
                subprocess.run(
                    [self.runtime_cmd, 'rm', '-f', self.container_name],
                    capture_output=True,
                )
        except FileNotFoundError:
            pass  # Runtime not installed

        if self._proxy:
            self._proxy.stop()
            self._proxy = None

    def exec(self, command: list[str]) -> subprocess.CompletedProcess:
        """Execute a command inside the VM.

        Args:
            command: Command and arguments to execute

        Returns:
            CompletedProcess with stdout/stderr
        """
        return subprocess.run(
            [self.runtime_cmd, 'exec', self.container_name] + command,
            capture_output=True,
            text=True,
        )
