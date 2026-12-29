"""Process settings from the environment (.env). Secrets live only here."""

from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", env_file=".env", extra="ignore")

    # live = real agents + real docker/kind; dry-run = fakes, zero model usage
    factory_mode: Literal["live", "dry-run"] = "dry-run"
    # gateway = identity comes from the auth gateway (X-Auth-User/Role via nginx); off = single-user dev
    auth_mode: Literal["off", "gateway"] = "off"
    # gateway mode: the file holding the secret the gateway adds to every request (identity.read_proof)
    gateway_proof_file: str | None = None
    factory_config: str = "/opt/factory/.agent-factory/config.yaml"
    # this install's own edits, merged over factory_config (gitignored; phase B). Compose sets it to the
    # read-only mount of .agent-factory/; unset, no override is read (tests never see a developer's file)
    factory_config_local: str | None = None
    factory_home: str = "/opt/factory"  # templates/, prompts/, plugin/
    data_dir: str | None = None  # overrides config.factory.data_dir

    # Model access — exactly one is needed in live mode (see docs/adr/0005)
    claude_code_oauth_token: str | None = None  # from `claude setup-token` (subscription)
    anthropic_api_key: str | None = None
    claude_code_use_bedrock: str | None = None

    # Publishing
    github_token: str | None = None
    # Read-only token for importing templates/skills from private GitHub repos
    skills_github_token: str | None = None
    # default skills fetched at image build (see images/factory/Dockerfile); if a
    # folder is missing here, it is fetched from GitHub on first start instead
    skill_seeds_dir: str = "/opt/factory/skill-seeds"
    git_author_name: str = "Agent Factory"
    git_author_email: str = "agent-factory@localhost"

    # overrides config `sandbox.mode`: "container" | "off" (empty = use the config)
    agent_sandbox: Literal["", "container", "off"] = ""

    cluster_name: str = "factory"
    dind_host: str = "dind"  # where kind's NodePorts are reachable from the engine
    app_host_port_base: int = 8081  # node_ports[i] -> host port base+i (inside dind)
    # where those ports are published on this machine, first-last (compose: FACTORY_APP_PORTS): a second factory
    # on one machine publishes its apps elsewhere, while dind and the kind cluster keep the same ports
    app_public_ports: str = "8081-8100"
    cors_origins: str = "http://localhost:8080,http://localhost:5173"

    def public_app_port(self, host_port: int) -> int:
        """The port a person opens an app on, for its port inside dind."""
        first = int(self.app_public_ports.split("-", 1)[0])
        return first + (host_port - self.app_host_port_base)

    def model_auth_configured(self) -> bool:
        return bool(self.claude_code_oauth_token or self.anthropic_api_key or self.claude_code_use_bedrock)
