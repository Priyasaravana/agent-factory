"""Typed loader for .agent-factory/config.yaml.

The config is the factory's public extension surface: most adopters change
YAML, templates, prompts and skills — never engine code.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import yaml
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from agent_factory.repo_sources import RepoSource

if TYPE_CHECKING:
    from agent_factory.base_images import BaseImage
    from agent_factory.packs import PackAdminSecret, PackBinding, PackOperate, PackPreview
    from agent_factory.readiness import StackRules

PolicyMode = Literal["auto", "manual", "off"]


class FactorySection(BaseModel):
    name: str = "agent-factory"
    max_concurrent_changes: int = Field(
        default=1, validation_alias=AliasChoices("max_concurrent_changes", "max_concurrent_runs")
    )
    data_dir: str = "/data"
    # never the UI's own host (S-04): `localhost` here is served as 127.0.0.1 (`local.off_the_factory_site`)
    public_app_base_url: str = "http://127.0.0.1"
    # more than one person uses this instance (assessment 2026-11-15, S-03): a shared factory runs
    # live only with the model gateway in api_key mode, so no sandbox holds a person's own model
    # credential (`gateway.shared_refusal`). A single-user laptop leaves it false.
    shared: bool = False


class Models(BaseModel):
    judgment: str = "opus"
    default: str = "sonnet"
    fast: str = "haiku"

    def resolve(self, tier_or_alias: str) -> str:
        return getattr(self, tier_or_alias, tier_or_alias)


class Blueprint(BaseModel):
    description: str = ""
    # what the blueprint works on (ADR-0030/0031): `new` builds from its pack's template;
    # `repo` works on a team's existing repository (no template, nothing deployed)
    target: Literal["new", "repo"] = "new"
    # the stack pack it builds with (ADR-0041): the pack gives template, verify command, stack,
    # port and chart; a field set here as well overrides the pack's and is recorded as evidence
    pack: str | None = None
    template: str | None = None
    verify_command: str = "make verify"
    # container-image vulnerability scan; {image} placeholder. Trivy's JSON report (`--format json`)
    # is parsed into findings the Build station routes by origin (ADR-0042); any other output falls
    # back to the command's exit code.
    scan_command: str | None = None
    scan_fail_on: Literal["critical", "high"] = "critical"  # lower severities are recorded, never block
    chart_path: str = "deploy/chart"
    # what its apps' pods may reach (S-02, `providers/app_network.py`): restricted = DNS and their own
    # namespace only; open = whatever the cluster allows, for apps that must call something outside
    app_egress: Literal["restricted", "open"] = "restricted"
    environment: str = "local"  # where its delivery steps run (see `environments`)
    # Quality gate station: the generated repo must reach this agent-readiness level (1-3)
    min_readiness_level: int = Field(default=3, ge=0, le=3)
    # secret scan of the worktree (runs in dind); {path} = the change worktree
    secret_scan_command: str | None = None
    # software bill of materials for the built image; {image} and {out} (a folder) are filled in
    sbom_command: str | None = None
    service_port: int = 8000
    # what this blueprint builds with; a product that requires anything else is asked
    # about before any build (stack.py). Empty: no check.
    stack: list[str] = Field(default_factory=list)
    node_ports: list[int] = Field(default_factory=lambda: [30080])

    _pack: PackBinding | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _template_for_new(self) -> Blueprint:
        if self.target == "new" and not (self.template or self.pack):
            raise ValueError("a blueprint that builds new products needs a `pack` (or a `template`)")
        if self.target == "repo":
            self.node_ports = []  # nothing is deployed
        return self

    def bind_pack(self, binding: PackBinding) -> None:
        """Set by `packs.bind` when the factory starts."""
        self._pack = binding

    @property
    def pack_binding(self) -> PackBinding | None:
        """The installed pack this blueprint builds with (None: no pack, or not bound yet)."""
        return self._pack

    @property
    def health_path(self) -> str:
        """The liveness path the deploy smoke check calls: the pack's, else `/healthz`."""
        return self._pack.health_live if self._pack else "/healthz"

    @property
    def ready_path(self) -> str:
        """The readiness path (dependencies reachable): the pack's, else `/readyz`. Checked with the
        liveness path after a rollback (ADR-0046)."""
        return self._pack.health_ready if self._pack else "/readyz"

    @property
    def e2e_command(self) -> str | None:
        """The pack's end-to-end command against the deployed app ({url}), if it has one."""
        return self._pack.e2e if self._pack else None

    @property
    def preview(self) -> PackPreview | None:
        """How the pack runs the app inside the sandbox for e2e before deploy (ADR-0043 §5)."""
        return self._pack.preview if self._pack else None

    @property
    def admin_secret(self) -> PackAdminSecret | None:
        """Where the pack's chart keeps the deployment's first admin (ADR-0044 §3), if it has one."""
        return self._pack.admin_secret if self._pack else None

    @property
    def base_images(self) -> tuple[BaseImage, ...]:
        """The pack's approved runtime images, default first (ADR-0045); empty without a pack."""
        return self._pack.base_images if self._pack else ()

    @property
    def operate(self) -> PackOperate | None:
        """What running this blueprint's products takes after delivery (J4): the pack's availability
        target, data commands and upkeep check. None: no pack, so nothing is declared."""
        return self._pack.operate if self._pack else None

    @property
    def pack_egress(self) -> tuple[str, ...]:
        """Egress this blueprint's products' sandboxes get on top of `sandbox.egress`."""
        return self._pack.egress if self._pack else ()

    @property
    def readiness_rules(self) -> StackRules | None:
        """How this blueprint's stack proves the stack-specific readiness signals (ADR-0041 §3)."""
        return self._pack.rules if self._pack else None

    @field_validator("node_ports", mode="before")
    @classmethod
    def _port_range(cls, v: Any) -> Any:
        """Accept "30080-30099" as well as an explicit list."""
        if isinstance(v, str) and "-" in v:
            lo, hi = (int(x) for x in v.split("-", 1))
            return list(range(lo, hi + 1))
        return v


class Policy(BaseModel, extra="allow"):
    mode: PolicyMode = "manual"
    # recover only: restarts in a row the factory resumes a change after at one station (J4)
    max_auto: int = Field(default=2, ge=1, le=20)


class Policies(BaseModel):
    implement: Policy = Policy(mode="auto")
    deploy: Policy = Policy(mode="auto")
    publish: Policy = Policy(mode="manual")
    merge: Policy = Policy(mode="manual")
    # after a factory restart: manual marks each interrupted change and waits for a person's Resume;
    # auto resumes it at its station (J4), at most `max_auto` (default 2) restarts in a row per change
    # before it waits for a person, so a station that takes the engine down can't loop
    recover: Policy = Policy(mode="manual")


class MirrorConfig(BaseModel):
    """The read-only Git mirror of the healthy-release record (issue #236, ADR-0057): one signed JSON record per
    product, pushed after every recorded release and every rollback to a repository the customer controls. Off
    until a repository is named."""

    repo: str | None = Field(default=None, pattern=r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9._/-]+$")
    branch: str = Field(default="main", pattern=r"^[A-Za-z0-9._/-]{1,100}$")
    token_ref: str | None = None  # a write token for that repository only, e.g. env://RELEASE_MIRROR_TOKEN


class ContinuityConfig(BaseModel):
    mirror: MirrorConfig = MirrorConfig()


_PINNED_IMAGE = r"^[a-z0-9./_-]+(:[A-Za-z0-9._-]+)?@sha256:[a-f0-9]{64}$"


class TelemetryConfig(BaseModel):
    """Products' telemetry (plans/telemetry-standards.md O4). The images the engine runs on a product's cluster
    for it: the bundled collector and the short-lived enforcement probe. Pinned by digest or not set at all
    (`scripts/pin-images.py --resolve --write` pins them); unset, bundled mode and the live enforcement check
    refuse with that instruction, never pulling a moving tag."""

    collector_image: str | None = Field(default=None, pattern=_PINNED_IMAGE)
    probe_image: str | None = Field(default=None, pattern=_PINNED_IMAGE)
    # the collector chart the engine installs beside a product (factory-owned, never the pack's)
    collector_chart: str = "cluster/charts/telemetry-collector"
    # adapters proved live on a cluster of their type (O7); the rest are preview and block production
    supported_for_production: list[str] = Field(default_factory=list)


class OperateConfig(BaseModel):
    """Run and maintain delivered products (roadmap J4): what the factory does on a schedule for
    every live product it built. Nothing here runs in dry-run unless a test asks."""

    enabled: bool = True
    probe_seconds: int = Field(default=60, ge=10, le=3600)  # how often a live product's health is read
    keep_samples_hours: int = Field(default=72, ge=1, le=24 * 90)
    backup_every_hours: float = Field(default=24, gt=0, le=24 * 30)
    keep_backups: int = Field(default=7, ge=1, le=365)
    # the largest backup (and final export) kept: a bigger one fails instead of filling the factory's
    # own data volume (the dump comes from the app's container, which agent-written code controls)
    max_backup_mb: int = Field(default=5120, ge=1, le=1024 * 1024)
    # a backup that has never been restored doesn't count: a drill restores the newest one
    restore_drill_every_days: float = Field(default=7, gt=0, le=365)
    upkeep_every_hours: float = Field(default=24, gt=0, le=24 * 30)
    # ask: findings wait on the product's Next iteration card for its owner; auto: the factory starts
    # the upkeep change itself when nothing else is running on the product (it spends model budget)
    upkeep_start: Literal["ask", "auto"] = "ask"
    # incident response (ADR-0049 §4, slice 0): restore service before any fix. auto: the engine re-applies
    # the recorded release or restarts the app by itself (it takes effect only once a factory restore drill
    # has passed on this install); ask: it proposes the step and the owner runs it; off: incidents wait for a
    # fix change, as before
    respond: Literal["auto", "ask", "off"] = "auto"
    respond_probe_seconds: int = Field(default=10, ge=5, le=300)  # readings while an incident is open
    restored_after: int = Field(default=3, ge=1, le=60)  # healthy readings in a row since the action
    max_actions_per_hour: int = Field(default=3, ge=1, le=20)  # ladder steps per product, every incident
    # restored and no recurrence for this long: resolved (if the window hasn't already come back within target,
    # which resolves it at once); the same breach within this long after resolution reopens the incident and the
    # ladder goes on from the step it reached
    resolve_after_hours: float = Field(default=24, gt=0, le=24 * 30)
    # an incident that began within this long after a release was delivered counts against its change
    incident_change_hours: float = Field(default=24, gt=0, le=24 * 30)


class RetireConfig(BaseModel):
    """End of life (roadmap J5)."""

    # archive the product's published repository on its host when the product is retired; off: the
    # repository is left as it is and the decommission record says so
    archive_repo: bool = True
    # how long a retired product's final data export is kept, in days after the retirement finished; then
    # the factory deletes it and records what it deleted (file, size, sha256). None: kept until a person
    # deletes it. The decommission record states the date when it is sealed.
    keep_export_days: int | None = Field(default=90, ge=1, le=3650)


class Gate(BaseModel):
    id: str
    after: str
    kind: Literal["feedback", "approval"] = "feedback"


class Budgets(BaseModel):
    max_attempts_per_station: int = 3
    max_loops_per_change: int = Field(
        default=6, validation_alias=AliasChoices("max_loops_per_change", "max_loops_per_run")
    )
    # time budget per run of a change; it restarts when a person approves, answers or resumes it
    change_wall_clock_minutes: float = Field(
        default=120, validation_alias=AliasChoices("change_wall_clock_minutes", "run_wall_clock_minutes")
    )
    # failure classes (ADR-0043): an infra failure is retried in place, with full jitter under each
    # step of the schedule (the last step repeats), and never counted as an attempt or a fix loop
    infra_retries: int = Field(default=3, ge=0, le=10)
    infra_backoff_seconds: list[float] = Field(default_factory=lambda: [20.0, 90.0, 300.0])
    # one agent call, in agent time (host sleep excluded): over the limit it is cancelled and the
    # change held; sending nothing for the stall time, it is cancelled and retried as infra
    agent_call_minutes: float = Field(default=45, gt=0, le=24 * 60)
    agent_stall_minutes: float = Field(default=15, gt=0, le=24 * 60)


class Limits(BaseModel):
    pause_at_utilization: float = 0.95


class IntegrationAuth(BaseModel):
    """How an integration authenticates. Never a credential itself: a secret
    reference (env://, file://, aws-sm://, vault://) resolved just in time, or a
    workload identity that needs no secret at all."""

    secret_ref: str | None = Field(default=None, validation_alias=AliasChoices("secret_ref", "secretRef"))
    identity: str | None = None  # e.g. "irsa": the pod's own role, no secret

    @field_validator("secret_ref")
    @classmethod
    def _is_reference(cls, v: str | None) -> str | None:
        if v is not None and "://" not in v:
            raise ValueError("secret_ref must be a reference like env://NAME or aws-sm://id#key, never a value")
        return v


class Integration(BaseModel):
    """An external system the factory delivers through. `provider` is the type
    (e.g. "local"); `settings` are non-secret options; `auth` points at the
    credential without containing it."""

    provider: str
    settings: dict[str, Any] = Field(default_factory=dict)
    auth: IntegrationAuth = Field(default_factory=IntegrationAuth)


class Environment(BaseModel):
    """Binds each delivery capability to an integration."""

    registry: str = "local"
    scan: str = "local"
    deploy: str = "local"
    publish: str = "local"


class SkillSource(BaseModel):
    """Skills installed on first start from a GitHub repo, pinned to a commit.
    Changing the pin here is how the default is reviewed (in a PR); after
    install, updates are managed in the Skills page."""

    repo: str  # owner/name
    ref: str = "main"  # followed by "check for update"
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    paths: list[str]  # skill folders (each contains SKILL.md)
    license: str | None = None


DEFAULT_EGRESS = [
    "api.anthropic.com:443",  # the model
    "pypi.org:443",  # Python packages (uv/pip)
    "files.pythonhosted.org:443",
    "registry.npmjs.org:443",  # Node packages (ADR-0033)
    "dind:8081-8100",  # apps on the local cluster (acceptance calls them over HTTP)
]


class PreflightConfig(BaseModel):
    """Readiness checks (ADR-0015): run at startup, every `interval_minutes`, on
    demand, and before a product or iteration starts (results reused for `max_age_seconds`)."""

    interval_minutes: int = 15
    max_age_seconds: int = 60
    # warn (never block) when the Docker disk is this full; `make clean-docker` frees it
    docker_disk_warn_percent: int = Field(default=85, ge=1, le=100)


class SandboxConfig(BaseModel):
    """Where agent tools and untrusted build/test commands run (ADR-0014).

    container: one throw-away container per agent session / verify command, in
               dind, on an internal network whose only exit is an allowlist proxy.
    off:       run in the factory container (development only: agents can then
               reach engine credentials and the Docker daemon)."""

    mode: Literal["container", "off"] = "container"
    image: str = "agent-factory-sandbox"
    network: str = "factory-sandbox"
    proxy: str = "factory-egress"
    memory: str = "4g"
    cpus: str = "2"
    pids: int = 512
    # /dev/shm: Docker's default is 64 MB, and Chromium (the e2e suites' browser) crashes ("Target
    # crashed") when several pages share it. It counts against `memory` only as it is used.
    shm_size: str = "1g"
    egress: list[str] = Field(default_factory=lambda: list(DEFAULT_EGRESS))
    # send an allowed destination elsewhere, keeping its host name (sandbox/egress.py)
    routes: list[str] = Field(default_factory=list)
    # where agents reach the model; set to the gateway when one is configured (ADR-0036)
    model_endpoint: str = "api.anthropic.com:443"


class AcceptableUseRule(BaseModel):
    """An operator's own acceptable-use rule (ADR-0027). Adds to the shipped ones;
    those can't be removed or turned off."""

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,40}$")
    title: str
    pattern: str  # regular expression, case-insensitive
    unless: str | None = None  # defensive work that matches `pattern` but is fine

    @field_validator("pattern", "unless")
    @classmethod
    def _compiles(cls, v: str | None) -> str | None:
        if v is not None:
            re.compile(v)
        return v


class ChangeRiskConfig(BaseModel):
    """Trust and change-risk policy (ADR-0027)."""

    acceptable_use: list[AcceptableUseRule] = Field(default_factory=list)
    # a risky change needs an admin other than the requester; on a single-admin install
    # the requester may approve their own after a cooling-off delay (flagged as break-glass)
    break_glass: bool = True
    cooling_off_minutes: int = Field(default=60, ge=0, le=7 * 24 * 60)
    # outside hosts generated apps may call without a hold (fnmatch patterns)
    allowed_hosts: list[str] = Field(default_factory=list)


class ExistingReposConfig(BaseModel):
    """Onboarding teams' existing repositories (ADR-0031)."""

    # hosts a repository URL may point at (https only, never credentials in the URL)
    allowed_hosts: list[str] = Field(default_factory=lambda: ["github.com"])
    # the blueprint new repo products use
    blueprint: str = "existing-repo"
    clone_timeout_seconds: int = Field(default=300, ge=10, le=3600)
    # pushing a branch and opening a pull request (ADR-0033): a reference, never a value.
    # A fine-grained token with Contents and Pull requests read/write on the repos.
    write_token_ref: str | None = "env://REPO_GITHUB_TOKEN"  # noqa: S105 - a reference, not a value
    pr_branch_prefix: str = Field(default="factory/", pattern=r"^[A-Za-z0-9._/-]{1,40}$")
    # following a change's pull request after it opens (J3, `pr_loop.py`): how the factory hears that
    # checks, reviews or the merge state moved. Either way it then reads the PR itself (REST), so both
    # give the same result; a person can always press Refresh on the change.
    #   poll:    every `pr_poll_minutes`, for every open PR. Works on a laptop with no public address.
    #   webhook: GitHub calls POST /api/hooks/github (signed with `pr_webhook_secret_ref`); a slow
    #            backstop poll (`pr_webhook_backstop_minutes`, 0 = none) catches a missed delivery.
    pr_updates: Literal["poll", "webhook"] = "poll"
    pr_poll_minutes: int = Field(default=5, ge=1, le=1440)
    pr_webhook_backstop_minutes: int = Field(default=60, ge=0, le=1440)
    pr_webhook_secret_ref: str | None = "env://REPO_WEBHOOK_SECRET"  # noqa: S105 - a reference, not a value
    # red CI on a followed PR (J3 slice 2): how many fixes a lane set to autonomous may start by itself on
    # one pull request; past it the change page still offers the fix to a member
    ci_fix_auto_rounds: int = Field(default=2, ge=0, le=10)
    # the team's feedback on a followed PR (J3 slice 3): how many answering changes a lane set to autonomous
    # may start by itself on one pull request; past it the change page still offers it to a member
    feedback_auto_rounds: int = Field(default=3, ge=0, le=10)
    # the REST API of the repos' host (GitHub Enterprise: https://<host>/api/v3)
    api_url: str = Field(
        default="https://api.github.com", pattern=r"^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._/-]*)?$"
    )

    # Repository sources (ADR-0047): how the factory reaches repos in other orgs or hosts, each with
    # its own token. These are the owner's, shown read-only; admins add more on Integrations.
    # The single-token settings above stay as the `default` source (every allowed host, any owner)
    # unless `default_source` is false.
    sources: list[RepoSource] = Field(default_factory=list)
    default_source: bool = True
    # the secret references an admin-made source may name (fnmatch): the UI can never point a source
    # at another credential (the model key, the publish token). Config sources are not limited.
    source_token_refs: list[str] = Field(default_factory=lambda: ["env://REPO_*"])

    @field_validator("write_token_ref", "pr_webhook_secret_ref")
    @classmethod
    def _is_reference(cls, v: str | None) -> str | None:
        if v is not None and "://" not in v:
            raise ValueError("secret settings must be a reference like env://NAME, never a value")
        return v

    @model_validator(mode="after")
    def _sources(self) -> ExistingReposConfig:
        from agent_factory.repo_sources import check_floor

        taken = {s.id for s in self.default_sources()}
        for s in self.sources:
            s.origin = "config"
            if s.id in taken:
                raise ValueError(f"existing_repos.sources: the id '{s.id}' is used twice (or by the default source)")
            taken.add(s.id)
            check_floor(s, self.allowed_hosts, self.source_token_refs)
        return self

    def legacy_host(self) -> str | None:
        """The host the single-token settings were made for: the allowed host `api_url` belongs to
        (github.com for the default API). None when no allowed host matches it."""
        from agent_factory.repo_sources import SourceError, api_host_ok

        for host in (h.lower() for h in self.allowed_hosts):
            try:
                api_host_ok(host, self.api_url)
            except SourceError:
                continue
            return host
        return None

    def default_sources(self) -> list[RepoSource]:
        """The single-token settings as sources (ADR-0047 §2), any owner, one per allowed host.
        Only the legacy host's source (`default`) carries `write_token_ref` and `pr_webhook_secret_ref`:
        a token is never sent to a host it wasn't made for. Every other allowed host gets a read-only
        source with no credentials (public repos, read anonymously) until an admin binds a source with
        its own token. Ids depend on the host, never on the list's order, so a product's recorded
        source stays on its host when the allowlist changes."""
        from agent_factory.repo_sources import ANY_OWNER, DEFAULT_ID, default_api_url, default_id_for

        if not self.default_source:
            return []
        legacy = self.legacy_host()
        out: list[RepoSource] = []
        for host in dict.fromkeys(h.lower() for h in self.allowed_hosts):
            if host == legacy:
                out.append(
                    RepoSource(
                        id=DEFAULT_ID,
                        title="Default (existing_repos settings)",
                        host=host,
                        api_url=self.api_url,
                        owners=[ANY_OWNER],
                        access="write",
                        token_ref=self.write_token_ref,
                        webhook_secret_ref=self.pr_webhook_secret_ref,
                        origin="default",
                    )
                )
            else:
                out.append(
                    RepoSource(
                        id=default_id_for(host),
                        title=f"Public repos on {host} (no token)",
                        host=host,
                        api_url=default_api_url(host),
                        owners=[ANY_OWNER],
                        access="read",
                        origin="default",
                    )
                )
        return out

    def config_sources(self) -> list[RepoSource]:
        """The default sources (when on), then the config's own."""
        return self.default_sources() + list(self.sources)


CheckName = Literal["secrets", "code", "dependencies", "config"]


class ChecksConfig(BaseModel):
    """Who answers each scan station's check (ADR-0035). The station is named after the
    check; the provider is the team's choice, made once here."""

    # local (open-source tool, the default) | github | snyk | agent
    providers: dict[CheckName, Literal["local", "github", "snyk", "agent"]] = Field(default_factory=dict)
    # a different catalogue tool for `local`, e.g. {code: my-scanner} (defined under `tools:`)
    local_tools: dict[CheckName, str] = Field(default_factory=dict)
    # when the provider can't answer (no token, not a repository, the tool didn't run)
    fallback: Literal["agent", "none"] = "agent"
    # references, never values: resolved for the step, passed through the environment
    snyk_token_ref: str | None = "env://SNYK_TOKEN"  # noqa: S105 - a reference, not a value
    github_token_ref: str | None = "env://REPO_GITHUB_TOKEN"  # noqa: S105 - a reference, not a value

    @field_validator("snyk_token_ref", "github_token_ref")
    @classmethod
    def _is_reference(cls, v: str | None) -> str | None:
        if v is not None and "://" not in v:
            raise ValueError("token references look like env://NAME, never a value")
        return v

    def token_ref(self, provider: str) -> str | None:
        return {"snyk": self.snyk_token_ref, "github": self.github_token_ref}.get(provider)


class ModelGatewayConfig(BaseModel):
    """Where agents reach the model (ADR-0036).

    direct:  agents call the model provider with the engine's credential (today's behaviour).
    litellm: agents call a LiteLLM gateway with a virtual key minted per agent call;
             `credential: api_key` keeps the provider key in the gateway only (anything
             others run), `subscription` forwards the agent's own Claude login per request."""

    provider: Literal["direct", "litellm"] = "direct"
    # as the engine and the sandboxes reach it (compose service name; sandboxes get an egress route)
    url: str = "http://model-gateway:4000"
    credential: Literal["api_key", "subscription"] = "api_key"
    # the gateway's admin (master) key: a reference, never a value
    admin_key_ref: str | None = "env://LITELLM_MASTER_KEY"  # noqa: S105 - a reference, not a value
    call_budget_usd: float = Field(default=5.0, gt=0)  # hard cap per agent call, enforced by the gateway
    change_budget_usd: float | None = Field(default=None, gt=0)  # the engine refuses new calls past this
    key_minutes: int = Field(default=180, ge=5, le=24 * 60)  # a virtual key's lifetime, even if never revoked
    allowed_models: list[str] = Field(default_factory=list)  # empty: whatever the gateway serves

    @field_validator("admin_key_ref")
    @classmethod
    def _is_reference(cls, v: str | None) -> str | None:
        if v is not None and "://" not in v:
            raise ValueError("admin_key_ref must be a reference like env://NAME, never a value")
        return v

    @field_validator("url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("model_gateway.url must be http(s)://host:port")
        return v


class SecondOpinionConfig(BaseModel):
    """Judging stations reviewed again by other models (ADR-0059); the engine merges the reports."""

    enabled: bool = False
    stations: list[str] = Field(default_factory=lambda: ["code-review"])  # station ids or handlers
    models: list[str] = Field(default_factory=list)  # each reviews on its own, after the primary
    mode: Literal["strict", "advisory"] = "strict"  # strict: any model's blocker blocks


class ModelPrice(BaseModel):
    """One model's price (ADR-0060), USD per million tokens. Wins over the gateway's and the shipped
    list prices: a negotiated rate, a vendor the gateway doesn't price, a local model at 0."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)
    cache_read: float | None = Field(default=None, ge=0)  # None: priced as input
    cache_write: float | None = Field(default=None, ge=0)  # None: priced as input
    vendor: str = ""


class ModelRoutingConfig(BaseModel):
    """Several models per tier, so no one model is a single point of failure (ADR-0059).

    Off by default: one model per tier (`models:`), as before. An admin can flip the switches and
    change the chains at runtime (`PUT /api/model-routing`); this section is the starting point."""

    enabled: bool = False  # the master switch
    failover: bool = True  # a call that fails because of the model moves to the next in its chain
    max_failovers: int = Field(default=2, ge=0, le=5)  # at most this many other models per agent call
    # tier -> models in order of preference; a tier left out keeps `models.<tier>` alone
    chains: dict[str, list[str]] = Field(default_factory=dict)
    # station id -> tier or model: the station's primary, instead of its agent spec's tier
    stations: dict[str, str] = Field(default_factory=dict)
    second_opinion: SecondOpinionConfig = SecondOpinionConfig()


class OrgColumn(BaseModel):
    """An org column between built-in phases (ADR-0039 §2): look-and-decide only."""

    id: str
    title: str = Field(min_length=2, max_length=60)
    after: str  # the built-in phase it follows
    allows: list[str] = Field(default_factory=lambda: ["read-repo"])
    gives: list[str] = Field(default_factory=lambda: ["report"])


class PhasesConfig(BaseModel):
    """The org's phase registry (ADR-0039 §2): the seven built-ins always, plus look-and-decide
    columns an admin adds, plus the phases of packs an admin installed (appended after operate)."""

    columns: list[OrgColumn] = Field(default_factory=list)
    # read as an alias of the top-level `packs:` (ADR-0041 §1) and folded into it
    packs: list[str] = Field(default_factory=list)


class RegistryLogin(BaseModel):
    """A sign-in for pulling base images (ADR-0045 §4): the token is a secret reference, passed to
    `docker login --password-stdin` for the build step only, never written to config or argv."""

    model_config = ConfigDict(extra="forbid")
    registry: str = Field(pattern=r"^[a-z0-9.-]+(:[0-9]{2,5})?$")
    username: str = Field(min_length=1, max_length=200)  # a literal, or env://NAME (not a secret: never masked)
    token: str = Field(min_length=6, max_length=300)  # a secret reference, never a value

    @field_validator("token")
    @classmethod
    def _a_reference(cls, v: str) -> str:
        if "://" not in v:
            raise ValueError("registry_logins.token must be a secret reference such as env://DOCKERHUB_TOKEN")
        return v


class FactoryConfig(BaseModel):
    version: int = 1
    timezone: str = "UTC"
    factory: FactorySection = FactorySection()
    models: Models = Models()
    # how each kind of app is built and run (ADR-0029; `product_lines:` before)
    blueprints: dict[str, Blueprint] = Field(validation_alias=AliasChoices("blueprints", "product_lines"))
    policies: Policies = Policies()
    gates: list[Gate] = Field(default_factory=list)
    budgets: Budgets = Budgets()
    limits: Limits = Limits()
    skill_prompts: dict[str, str] = Field(default_factory=dict)
    default_skills: list[SkillSource] = Field(default_factory=list)
    integrations: dict[str, Integration] = Field(default_factory=dict)
    # read-only token for importing templates/skills from private GitHub repos
    skills_github_token_ref: str | None = "env://SKILLS_GITHUB_TOKEN"  # noqa: S105 - a reference, not a value
    environments: dict[str, Environment] = Field(default_factory=dict)
    sandbox: SandboxConfig = SandboxConfig()
    preflight: PreflightConfig = PreflightConfig()
    change_risk: ChangeRiskConfig = ChangeRiskConfig()
    existing_repos: ExistingReposConfig = ExistingReposConfig()
    # tool stations (ADR-0034): add tools or override the built-in ones (image, command …),
    # e.g. pin a reviewed digest: {semgrep: {image: "semgrep/semgrep@sha256:…"}}
    tools: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # sign-ins for pulling approved base images (ADR-0045 §4), named by a pack's `base_images[].login`
    registry_logins: dict[str, RegistryLogin] = Field(default_factory=dict)
    # which provider answers each check (ADR-0035): local tool, GitHub, Snyk or an agent
    checks: ChecksConfig = ChecksConfig()
    # where agents reach the model (ADR-0036): direct, or a gateway with a virtual key per call
    model_gateway: ModelGatewayConfig = ModelGatewayConfig()
    # more than one model (ADR-0059): failover chains per tier, station pins, second opinions
    model_routing: ModelRoutingConfig = ModelRoutingConfig()
    # model -> price (USD / MTok) over the gateway's and the shipped list prices (ADR-0060)
    model_prices: dict[str, ModelPrice] = Field(default_factory=dict)
    # org roles a station may name as its owner, besides the built-in ones (ADR-0037):
    # product-owner, tech-lead, security, qa. Id -> title, e.g. {release-manager: Release manager}
    roles: dict[str, str] = Field(default_factory=dict)
    # the factory default lanes (ADR-0039): id -> the lane template each is seeded from. A change
    # runs the lane its product is assigned for its kind (an org workflow), else the default lane
    # for (works_on, kind). Defaults are always there: edits become new versions, and "back to
    # factory default" restores the template. `use_factory_defaults` ignores every assignment.
    workflows: dict[str, str] = Field(
        default_factory=lambda: {
            lane: f"workflow-templates/standard/lanes/{lane}.yaml"
            for lane in ("new-product", "product-change", "repo-assessment", "repo-change")
        }
    )
    use_factory_defaults: bool = False
    phases: PhasesConfig = PhasesConfig()
    operate: OperateConfig = OperateConfig()  # run and maintain (J4)
    continuity: ContinuityConfig = ContinuityConfig()  # the factory is not a single point of failure (#236)
    telemetry: TelemetryConfig = TelemetryConfig()  # products' telemetry (O4)
    retire: RetireConfig = RetireConfig()  # end of life (J5)
    # the packs an admin installed, after reviewing them (ADR-0039 §2, ADR-0041): folders with a
    # pack.yaml, relative to the factory home. `phases.packs` is read as an alias.
    packs: list[str] = Field(default_factory=list)

    _stack_packs: dict[str, PackBinding] = PrivateAttr(default_factory=dict)
    # dotted paths the install's config.local.yaml set (phase B); empty when there is none
    _local_overrides: list[str] = PrivateAttr(default_factory=list)

    @property
    def local_overrides(self) -> list[str]:
        return list(self._local_overrides)

    def bind_stack_packs(self, packs: dict[str, PackBinding]) -> None:
        """Set by `packs.install`: every installed stack pack, by id, for team repos (ADR-0041 §5)."""
        self._stack_packs = dict(packs)

    @property
    def stack_packs(self) -> dict[str, PackBinding]:
        """The installed stack packs by id (empty until `packs.install` runs)."""
        return self._stack_packs

    @model_validator(mode="after")
    def _routing_runs(self) -> FactoryConfig:
        from agent_factory import model_routing

        problems = model_routing.errors(
            model_routing.effective(self.model_routing, None),
            self.models,
            self.model_gateway.provider,
            self.model_gateway.allowed_models,
        )
        if problems:
            raise ValueError("model_routing: " + "; ".join(problems))
        return self

    @model_validator(mode="after")
    def _fold_pack_alias(self) -> FactoryConfig:
        if self.phases.packs:
            self.packs = list(dict.fromkeys([*self.packs, *self.phases.packs]))
            self.phases.packs = []
        return self

    @field_validator("roles")
    @classmethod
    def _role_ids(cls, v: dict[str, str]) -> dict[str, str]:
        from agent_factory.contract import ROLE_ID

        bad = [r for r in v if not ROLE_ID.match(r)]
        if bad:
            raise ValueError(f"role ids {bad} must be lowercase letters, digits and dashes")
        return v

    def role_ids(self) -> list[str]:
        from agent_factory.contract import BUILTIN_ROLES

        return [*BUILTIN_ROLES, *(r for r in self.roles if r not in BUILTIN_ROLES)]

    @model_validator(mode="after")
    def _local_defaults(self) -> FactoryConfig:
        # today's behaviour needs no config: a `local` integration and environment always exist
        self.integrations.setdefault(
            "local",
            Integration(provider="local", auth=IntegrationAuth(secret_ref="env://GITHUB_TOKEN")),  # noqa: S106
        )
        local = self.integrations["local"]
        if local.provider == "local" and not (local.auth.secret_ref or local.auth.identity):
            local.auth.secret_ref = "env://GITHUB_TOKEN"  # noqa: S105 - the pre-phase-2 default, as a reference
        self.environments.setdefault("local", Environment())
        return self

    # ---------------------------------------------------------- workflows --
    CHANGE_KINDS: ClassVar[tuple[str, ...]] = ("feature", "bug", "upkeep")

    def workflow_templates(self) -> dict[str, str]:
        """The factory default lanes and the template each is seeded from."""
        return dict(self.workflows)

    def blueprints_for(self, works_on: str) -> list[str]:
        """Blueprints whose products a lane working on `works_on` (factory | repo) serves."""
        return [b for b, bp in self.blueprints.items() if ("repo" if bp.target == "repo" else "factory") == works_on]

    def eval_blueprint(self, works_on: str) -> str | None:
        """The blueprint an evaluation builds its products with (ADR-0025): the first one that
        builds new products; only lanes working on new builds are evaluated."""
        return next((b for b in self.blueprints_for(works_on) if self.blueprints[b].target == "new"), None)

    def skill_overlay(self, skills: list[str]) -> str:
        parts = [
            f"Project guidance for skill `{name}`:\n{self.skill_prompts[name].strip()}"
            for name in skills
            if name in self.skill_prompts
        ]
        return "\n\n".join(parts)


# ------------------------------------------------------- the local override --
# The tracked `.agent-factory/config.yaml` is the shipped default; an install's own edits go in the
# gitignored `config.local.yaml` beside it (phase B), merged on top, so a pull never collides with them.
LOCAL_NAME = "config.local.yaml"


def merge(base: Any, local: Any, at: str = "") -> tuple[Any, list[str]]:
    """Pure: `local` laid over `base`. Mappings merge key by key; anything else (a list, a scalar,
    null) replaces what `base` had. Returns the merged document and the dotted paths `local` set."""
    if isinstance(base, dict) and isinstance(local, dict):
        out = dict(base)
        paths: list[str] = []
        for k, v in local.items():
            sub = f"{at}.{k}" if at else str(k)
            out[k], p = merge(base.get(k), v, sub) if k in base else (v, [sub])
            paths += p
        return out, paths
    return local, [at] if at else []


def diff(base: Any, mine: Any, at: str = "") -> tuple[dict[str, Any], list[str]]:
    """Pure: the smallest override that turns `base` into `mine`, and keys `mine` dropped (an override
    can't remove a key: those are reported, never guessed). Used once to move local edits out of the
    tracked file (`agent-factory config split-local`)."""
    if not (isinstance(base, dict) and isinstance(mine, dict)):
        raise ValueError("both documents must be mappings")
    out: dict[str, Any] = {}
    dropped: list[str] = []
    for k, v in mine.items():
        sub = f"{at}.{k}" if at else str(k)
        if k not in base:
            out[k] = v
        elif isinstance(base[k], dict) and isinstance(v, dict):
            inner, d = diff(base[k], v, sub)
            dropped += d
            if inner:
                out[k] = inner
        elif base[k] != v:
            out[k] = v
    dropped += [f"{at}.{k}" if at else str(k) for k in base if k not in mine]
    return out, dropped


def local_path_for(path: str | Path) -> Path:
    return Path(path).with_name(LOCAL_NAME)


def load_config(path: str | Path, local: str | Path | None = None) -> FactoryConfig:
    """The config at `path`, with `local` (an install's override) merged on top when that file exists.
    Callers that run the factory pass `Settings.factory_config_local`; tests pass none, so a developer's
    own override never changes what the tests see."""
    raw = yaml.safe_load(Path(path).read_text()) or {}
    paths: list[str] = []
    if local is not None and Path(local).is_file():
        over = yaml.safe_load(Path(local).read_text()) or {}
        if not isinstance(over, dict):
            raise ValueError(f"{local}: the local override must be a mapping, like config.yaml")
        raw, paths = merge(raw, over)
    cfg = FactoryConfig.model_validate(raw)
    cfg._local_overrides = paths
    return cfg


def load_factory_config(settings: Any) -> FactoryConfig:
    """The running factory's config: `settings.factory_config` plus its local override."""
    return load_config(settings.factory_config, settings.factory_config_local)
