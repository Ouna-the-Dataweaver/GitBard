from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from urllib.parse import quote, urlsplit

from .process import run_process
from .security import redact_token


class BotGitLab:
    """All new-review GitLab traffic uses an explicit, verified service identity."""

    def __init__(self, state_dir: Path, cancelled=lambda: False):
        self.url = os.getenv("GITLAB_URL", "").rstrip("/")
        parsed = urlsplit(self.url)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.path
            or parsed.username
        ):
            raise ValueError("GITLAB_URL must be an HTTPS GitLab origin")
        self.host = parsed.netloc
        self.token = os.getenv("GITBARD_GITLAB_TOKEN", "")
        if not self.token:
            raise ValueError(
                "Set GITBARD_GITLAB_TOKEN for ais-bugbard; personal credentials are not used"
            )
        self.username = os.getenv("GITBARD_BOT_USER", "ais-bugbard")
        self.cancelled = cancelled
        config_dir = state_dir / "glab"
        config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # A real isolated config file prevents fallback to personal configuration.
        config_path = config_dir / "config.yml"
        if not config_path.exists():
            config_path.write_text(
                json.dumps({"host": self.host, "hosts": {self.host: {}}})
            )
            config_path.chmod(0o600)
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key
            in {
                "PATH",
                "LANG",
                "LC_ALL",
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
                "HTTPS_PROXY",
                "HTTP_PROXY",
                "NO_PROXY",
            }
        }
        self.env.update(
            {
                "GLAB_CONFIG_DIR": str(config_dir.resolve()),
                "GITLAB_HOST": self.host,
                "GITLAB_TOKEN": self.token,
                "GLAB_USE_KEYRING": "false",
                "GLAB_CHECK_UPDATE": "false",
                "GLAB_SEND_TELEMETRY": "false",
                "GIT_TERMINAL_PROMPT": "0",
            }
        )

    def redact(self, text: str) -> str:
        return redact_token(text, self.token)

    def request(self, endpoint: str, *, method: str = "GET", data=None):
        if endpoint.startswith(("/", "http")) or ".." in endpoint.split("/"):
            raise ValueError("Expected a relative GitLab API endpoint")
        args = ["glab", "api", "--hostname", self.host, "--method", method, endpoint]
        body = None
        if data is not None:
            args += ["--header", "Content-Type: application/json", "--input", "-"]
            body = json.dumps(data)
        result = run_process(args, env=self.env, stdin=body, cancelled=self.cancelled)
        if result.returncode:
            raise RuntimeError(
                f"GitLab {method} {endpoint}: {self.redact(result.stderr)[-1200:]}"
            )
        return json.loads(result.stdout)

    def verify_identity(self):
        user = self.request("user")
        if user.get("username") != self.username:
            raise RuntimeError(
                f"Expected GitLab account {self.username}; refusing another account"
            )
        return user

    def pages(self, endpoint: str, limitations: list[str], max_pages: int = 10) -> list:
        items = []
        separator = "&" if "?" in endpoint else "?"
        for page in range(1, max_pages + 1):
            batch = self.request(f"{endpoint}{separator}per_page=100&page={page}")
            if not isinstance(batch, list):
                raise ValueError(f"Expected a list from {endpoint}")
            items.extend(batch)
            if len(batch) < 100:
                return items
        limitations.append(
            f"Pagination limit reached for {endpoint}; context may be incomplete."
        )
        return items

    def clone(self, project: dict, sha: str, iid: int, workspace: Path):
        clone_url = project["http_url_to_repo"]
        if (
            urlsplit(clone_url).netloc != self.host
            or urlsplit(clone_url).scheme != "https"
        ):
            raise ValueError("Clone URL does not belong to the configured GitLab host")
        git_env = {
            **self.env,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        basic = base64.b64encode(f"oauth2:{self.token}".encode()).decode()
        git_env.update(
            {
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "",
                "GIT_CONFIG_KEY_1": f"http.{self.url}/.extraHeader",
                "GIT_CONFIG_VALUE_1": f"Authorization: Basic {basic}",
            }
        )
        for args, cwd in [
            (["git", "clone", "--no-checkout", "--", clone_url, str(workspace)], None),
            (["git", "fetch", "origin", f"refs/merge-requests/{iid}/head"], workspace),
            (["git", "checkout", "--detach", sha], workspace),
        ]:
            result = run_process(
                args, env=git_env, cwd=cwd, timeout=180, cancelled=self.cancelled
            )
            if result.returncode:
                raise RuntimeError(
                    f"Git workspace setup failed: {self.redact(result.stderr)[-1200:]}"
                )


def project_key(value: int | str) -> str:
    return quote(str(value), safe="")
