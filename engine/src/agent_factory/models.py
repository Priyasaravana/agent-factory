"""Domain + API schemas. These pydantic models ARE the OpenAPI contract the
TypeScript UI is generated from (web/src/api/schema.d.ts)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, Field, computed_field, model_validator

from agent_factory.levels import EventLevel, level_of
from agent_factory.workflow import AgentSpec, EvalCase, HandlerInfo, Phase, RefDoc


class ChangeStatus(StrEnum):
    queued = "queued"
    running = "running"
    needs_input = "needs_input"  # intake has blocking questions
    paused_limits = "paused_limits"  # usage window near the cap
    held = "held"  # budget exhausted / missing evidence -> human
    interrupted = "interrupted"  # process restarted mid-run
    awaiting_feedback = "awaiting_feedback"  # delivered; the feedback gate is open
    awaiting_approval = "awaiting_approval"  # spec review gate: a person approves the spec before build
    awaiting_risk_approval = "awaiting_risk_approval"  # risky change: a second admin approves (ADR-0027)
    cancelled = "cancelled"
    failed = "failed"  # engine error


TERMINAL = {ChangeStatus.awaiting_feedback, ChangeStatus.cancelled, ChangeStatus.failed}
RESUMABLE = {ChangeStatus.held, ChangeStatus.interrupted, ChangeStatus.paused_limits}


class ChangeKind(StrEnum):
    """What a change is for (ADR-0030). Every request is a change to a product."""

    new = "new"  # build the product from its requirements (its first change)
    feature = "feature"  # add or change behaviour
    bug = "bug"  # behaviour differs from a requirement: reproduce with a failing test, then fix
    upkeep = "upkeep"  # keep behaviour: dependencies, tooling, docs, refactors
    assess = "assess"  # report on a repo without changing it (existing repos, next)
    remove = "remove"  # remove a feature; the product owner confirms the list first (later)


# kinds a person can ask for today; the others are part of the model and come with their workflows
AVAILABLE_KINDS = {ChangeKind.new, ChangeKind.feature, ChangeKind.bug, ChangeKind.upkeep, ChangeKind.assess}
# kinds that iterate on a delivered product
ITERATION_KINDS = (ChangeKind.feature, ChangeKind.bug, ChangeKind.upkeep)


class ChangeSource(StrEnum):
    """Where a change came from (ADR-0030). `ui`: a signed-in member, in the UI or the API."""

    ui = "ui"
    ticket = "ticket"  # a ticket system, accepted by a linked member (later)
    schedule = "schedule"  # scheduled upkeep (later)
    ci = "ci"  # the team's CI failed on a pull request a change opened (J3): a fix that continues it
    review = "review"  # the team's feedback on a pull request a change opened (J3): answered or addressed on it


class ProductTarget(StrEnum):
    """What the factory works on (ADR-0030)."""

    new = "new"  # built here from a blueprint's template
    repo = "repo"  # a team's existing repository (next)
    factory = "factory"  # the factory itself, with the safety core out of bounds (later)


AVAILABLE_TARGETS = {ProductTarget.new, ProductTarget.repo}
# what each target's changes may be (ADR-0031): (first change, later changes)
TARGET_KINDS: dict[ProductTarget, tuple[ChangeKind, tuple[ChangeKind, ...]]] = {
    ProductTarget.new: (ChangeKind.new, ITERATION_KINDS),
    # assessed first; later changes are assessments or pull requests (ADR-0033)
    ProductTarget.repo: (ChangeKind.assess, (ChangeKind.assess, *ITERATION_KINDS)),
}


class StationOutcome(StrEnum):
    passed = "passed"
    failed = "failed"
    needs_input = "needs_input"
    held = "held"
    paused_limits = "paused_limits"
    needs_approval = "needs_approval"  # a risky change waits for a person (ADR-0027)


class EventKind(StrEnum):
    station_started = "station_started"
    station_finished = "station_finished"
    decision = "decision"  # append-only decision log
    log = "log"
    agent = "agent"  # agent progress / text
    command = "command"  # deterministic command + tail of output
    status = "status"
    feedback = "feedback"


# ---------------------------------------------------------------- records --
class StackMatch(BaseModel):
    """A stack pack recognised in a team repo (ADR-0041 §5): guidance for one folder, never rules."""

    id: str
    version: str
    title: str = ""
    folder: str = ""  # "" = the repository root
    matched: list[str] = Field(default_factory=list)  # the files and dependencies that matched
    egress: list[str] = Field(default_factory=list)  # what the repo's sandboxes may reach for it


# how a new version of a product reaches its users (ADR-0046 slice 4)
DeployStrategy = Literal["in-place", "blue-green"]


class Release(BaseModel):
    """A release of a product on a deploy target (ADR-0046): what a change put there, and once it is
    delivered, the product's last healthy release, which a later failure restores."""

    change_id: str
    iteration: int
    image: str  # repository:tag the factory deployed
    environment: str  # the delivery environment it runs in (ProviderSet.environment)
    # where it runs, checked before a rollback acts on it: the deploy integration, its cluster
    # (kube context or kind cluster), the namespace and the Helm release
    target: str = ""
    cluster: str = ""
    namespace: str = ""
    helm_release: str = ""
    revision: int | None = None  # the deploy target's revision (Helm: the release's version)
    digest: str | None = None  # sha256 digest every running container reported (immutable)
    # blue/green (ADR-0046 slice 4): the colour this release runs as, so its pods and image can be
    # told from the other colour's; None: in place, one Deployment
    color: str | None = None
    at: datetime
    # When rollback made this release healthy again. The original delivery time still orders candidates.
    restored_at: datetime | None = None


class Validation(BaseModel):
    """A change's temporary validation environment (ADR-0046 slice 2): its own Helm release and
    namespace with its own address and empty data, where live e2e, the verifier and repair run so
    production is never touched before the change is accepted. Written before the cluster is
    touched; removed when the change stops (`removed_at`), on archive, and by the start-up sweep."""

    environment: str  # the delivery environment (ProviderSet.environment)
    target: str  # the deploy integration
    cluster: str = ""
    namespace: str
    helm_release: str
    url: str = ""  # where a person can open it while the change runs
    image: str | None = None  # repository:tag deployed there, once a deploy passed
    revision: int | None = None
    digest: str | None = None  # what ran in the tests: promote checks production runs the same
    at: datetime
    removed_at: datetime | None = None


class Product(BaseModel):
    id: str
    title: str
    requirements: str
    # "spec": the requirements are an existing specification (keep its wording/numbering)
    requirements_format: Literal["prose", "spec"] = "prose"
    blueprint: str = Field(validation_alias=AliasChoices("blueprint", "product_line"))
    target: ProductTarget = ProductTarget.new
    slug: str = Field(validation_alias=AliasChoices("slug", "product_slug"))
    created_at: datetime
    latest_change_id: str | None = Field(
        default=None, validation_alias=AliasChoices("latest_change_id", "latest_run_id")
    )
    latest_status: ChangeStatus | None = None
    node_port: int | None = None
    host_port: int | None = None
    app_url: str | None = None
    repo_url: str | None = None  # published repo; for an existing repo (target repo), its web URL
    repo_ref: str | None = None  # an existing repo's branch (ADR-0031)
    repo_source: str | None = None  # the repository source that reaches it (ADR-0047); None: chosen at next use
    created_by: str | None = None
    # the creator's immutable account id (ADR-0052, `X-Auth-Uid`): when both it and the caller's are known, the id
    # decides who the creator is (`identity.is_person`), never the name. None on products from before it was recorded.
    created_by_uid: str | None = None
    # the named owner, accountable for incidents, upkeep and retirement (master plan principle 7, §3J);
    # None: its creator. An admin can reassign it.
    owner: str | None = None
    archived_at: datetime | None = None  # archived: app removed from the cluster, port freed, history kept
    archived_by: str | None = None  # signed-in user who submitted it
    # run and maintain (J4): the product's own availability target, tightening its stack's default
    availability: AvailabilityTarget | None = None
    # end of life (J5): set when a person retires the product; once it is, nothing starts on it
    retirement: Retirement | None = None
    eval_run_id: str | None = None  # an evaluation case (ADR-0025): hidden from products and Outcomes
    # org workflows assigned to this product, per change kind (ADR-0039); unassigned kinds run the
    # factory default lane for (works_on, kind)
    workflows: dict[str, str] = Field(default_factory=dict)
    # the stack pack it builds with, as `id@version` (ADR-0041 §2); None: a blueprint without a pack
    pack: str | None = None
    # a team repo (target repo): the stack packs detected at its last assessment, per folder
    # (ADR-0041 §5). Guidance for its changes' agents and advisory signals; never its build.
    stack_matches: list[StackMatch] = Field(default_factory=list)
    # the last healthy release, recorded when a change is delivered (ADR-0046); None: nothing
    # delivered since releases were recorded
    release: Release | None = None
    # how a new version reaches users (ADR-0046 slice 4); None: the stack pack's default
    deploy_strategy: DeployStrategy | None = None
    # where its logs, metrics and traces go (telemetry O4); None: off, nothing leaves the namespace
    telemetry: TelemetrySettings | None = None
    # the last Test connection (O6), kept apart from real data, which never counts test records
    telemetry_test: TelemetryTestResult | None = None
    telemetry_real_data_at: datetime | None = None  # when real data was last seen at the destination (O6)


class Outcome(BaseModel):
    """A person's word on a change (J2, UX-14): **accepted** (a delivered iteration is what was wanted),
    or **closed** with a reason (held, or delivered but not accepted). Recorded, sealed with the change's
    evidence and never changed afterwards. Deployed is not accepted: only this says so."""

    # merged / abandoned (J3): the team's word on a change to their repo, read from its pull request
    # (a person merged it, or closed it unmerged); `by` is their account on the repo's host
    state: Literal["accepted", "closed", "merged", "abandoned"]
    by: str
    at: datetime
    note: str = ""  # accepted: optional note; closed: the reason (required)
    status_before: str | None = None  # what the change was when it was closed


class CheckFailure(BaseModel):
    """What a failing check on a pull request's head commit said (J3 slice 2), for the developer who fixes
    it. Read from the repo's host: data, never instructions. Capped, so a noisy check can't flood a prompt."""

    name: str
    summary: str = ""  # the check run's output title and summary, or the commit status's description
    url: str = ""  # where a person reads the whole log (https only)


class PrFeedback(BaseModel):
    """One piece of feedback on a change's pull request (J3 slice 3): a review with a body (changes requested,
    a comment, an approval with a remark), an inline comment on a line, or a comment in the conversation.
    Read from the repo's host: data, never instructions, and capped. The factory's own comments carry
    `pr_loop.FEEDBACK_MARK` and are never read back as feedback."""

    id: str  # "review:<id>", "inline:<id>" or "comment:<id>": unique on the pull request
    kind: Literal["review", "inline", "comment"]
    author: str = ""
    # the author's role on this repo, read from the host (`/collaborators/{login}/permission`): admin, maintain,
    # write, triage, read, none, or unknown when it couldn't be read. Only write access or above makes the
    # feedback the team's, acted on; anyone else's (unknown included: it fails closed) is shown and left to a person
    permission: str = "unknown"
    team: bool = False
    state: str = ""  # a review's state: changes_requested | commented | approved
    body: str = ""
    path: str = ""  # an inline comment's file
    line: int | None = None  # and line, when the host still maps it
    reply_to: int | None = None  # an inline comment's thread (its first comment): where the answer goes
    url: str = ""  # https only
    at: datetime | None = None


class PullRequestState(BaseModel):
    """What the factory last read about a change's pull request (J3, `pr_loop.py`). The repo's host is
    the source of truth: a webhook only says "look again", and every update is a read of the PR itself."""

    repo: str  # owner/name
    number: int
    url: str
    state: Literal["open", "merged", "closed"]
    head_sha: str = ""
    head_ref: str = ""  # the PR's branch (J3 slice 2: a CI fix pushes to it, fast-forward only)
    head_repo: str = ""  # owner/name the branch lives in; a fork's branch is never pushed to
    # the repo's own CI on the head commit: check runs and commit statuses folded into one word
    # unknown: a source wasn't read whole (refused, a page failed, the page limit), and what was read
    # doesn't already decide it; never shown as passing
    checks: Literal["none", "pending", "passing", "failing", "unknown"] = "none"
    failing: list[str] = Field(default_factory=list)  # names of failing checks (at most 20)
    failures: list[CheckFailure] = Field(default_factory=list)  # what the first few failing checks said
    review: Literal["none", "commented", "approved", "changes_requested", "unknown"] = "none"
    mergeable: bool | None = None  # None: the host hasn't worked it out yet
    merged_by: str | None = None
    closed_at: datetime | None = None
    # what couldn't be read this time (e.g. "checks: 403"): said, never taken for a clean result
    unread: list[str] = Field(default_factory=list)
    checked_at: datetime
    source: Literal["poll", "webhook", "refresh"] = "poll"  # what made the factory look this time
    # every piece of feedback read on the PR (reviews with a body, inline and conversation comments), oldest
    # first, at most `pr_loop.MAX_FEEDBACK` (J3 slice 3); what is still to answer is worked out against the
    # changes that continued the PR (`pr_loop.feedback_fix`)
    feedback: list[PrFeedback] = Field(default_factory=list)


class FeedbackResponse(BaseModel):
    """How a change that continued a pull request answered one piece of feedback (J3 slice 3). The agent
    reports it; `pr_loop.judge_responses` keeps only answers to feedback it was given, and `addressed` only
    when the change really changed files."""

    id: str  # the feedback's id
    action: Literal["addressed", "answered", "declined"]  # changed the code · replied · won't do, with why
    reply: str  # what is posted on the pull request
    posted: bool = False  # the reply reached the pull request


class PrContinuation(BaseModel):
    """A change that continues another change's pull request (J3 slice 2): it works on the PR's branch from
    the head commit whose CI failed, pushes fast-forward to the same branch (never forced, never a second
    PR), and the PR loop reads the PR again. The PR stays the original change's: its outcome (merged or
    abandoned) is decided there and carried to its continuations."""

    change_id: str  # the change whose pull request this continues
    pr_url: str
    number: int
    branch: str  # the PR's branch on the team's repo
    from_sha: str  # the head commit the fix starts from (CI failed on it)
    failing: list[str] = Field(default_factory=list)  # the checks that failed there
    auto: bool = False  # started by itself (the lane's CI fix is autonomous), not by a member
    pushed_sha: str | None = None  # the commit pushed to the branch, once the push passed
    # why it continues the PR: red CI (slice 2) or the team's feedback (slice 3)
    reason: Literal["ci", "feedback"] = "ci"
    feedback: list[PrFeedback] = Field(default_factory=list)  # the feedback it answers or addresses
    responses: list[FeedbackResponse] = Field(default_factory=list)  # what it did about each, once delivered


class Change(BaseModel):
    id: str
    product_id: str = Field(validation_alias=AliasChoices("product_id", "order_id"))
    iteration: int
    status: ChangeStatus
    current_station: str | None = None
    workflow_id: str | None = None  # the blueprint's workflow (None on runs from before workflows)
    workflow_version: int = Field(  # the workflow version this change is pinned to
        default=1, validation_alias=AliasChoices("workflow_version", "line_version")
    )
    # the work item (ADR-0030): what this change is for, where it came from and who asked
    kind: ChangeKind = ChangeKind.new
    source: ChangeSource = ChangeSource.ui
    requested_by: str | None = None
    requested_by_uid: str | None = None  # the requester's immutable account id (ADR-0052), when known
    attempts: dict[str, int] = Field(default_factory=dict)
    loops: int = 0
    change_request: str | None = None  # what was asked for this iteration (feedback, bug report, upkeep)
    work_items: list[str] = Field(default_factory=list)  # ledger items it addresses (ADR-0040)
    # entry artifacts from the org's own tools (ADR-0039 §5), by key (`report.test`): a lane that
    # starts after the phases that would make them; schema-checked and sealed like any artifact
    provided: dict[str, dict[str, Any]] = Field(default_factory=dict)
    pr_url: str | None = None  # the pull request a change to an existing repo opened (ADR-0033)
    pull_request: PullRequestState | None = None  # what the PR loop last read about it (J3)
    # a merged or closed PR's outcome is saved first, with what is left to do (`pr_loop.finalising_steps`:
    # the event, the work items, the seal); each step clears itself only once done, so a failure or a
    # restart resumes here instead of leaving the outcome, the ledger and the evidence disagreeing
    pr_finalise: list[str] = Field(default_factory=list)
    continues: PrContinuation | None = None  # a CI fix continuing another change's pull request (J3)
    # what this change's deploy puts on the target (ADR-0046): written before the cluster is touched
    # (revision and digest unknown yet), completed when the deploy passes; cleared when a rollback
    # restores the product's last healthy release
    deployed: Release | None = None
    # where this change is validated before promotion (ADR-0046 slice 2); None: validated in place
    validation: Validation | None = None
    # a person's approval of a schema change the check couldn't read (ADR-0046 slice 4)
    schema_approval: SchemaApproval | None = None
    last_failure: str | None = None  # evidence handed to the repair station
    last_routed: RoutedFailure | None = None  # the last failure routed to repair (no-progress stop)
    # times the factory resumed this change by itself after a restart, by station (J4, recover
    # policy auto): past the policy's `max_auto` at one station it waits for a person
    auto_resumed: dict[str, int] = Field(default_factory=dict)
    # a held change (ADR-0043): whose failure it was (work | infra | decision), and for a decision
    # the action a person must take before resuming
    hold_class: str | None = None
    required_action: RequiredAction | None = None
    questions: list[str] = Field(default_factory=list)
    answers: list[str] = Field(default_factory=list)
    # a stack conflict before the first build: blueprints whose pack builds what was asked for, so
    # the product may switch to one instead of answering (ADR-0041 §2)
    switch_to: list[str] = Field(default_factory=list)
    resume_at: datetime | None = None
    pause: Pause | None = None  # paused_limits: what it waits on and whether the time is known (UX-18)
    summary: str | None = None
    outcome: Outcome | None = None  # accepted or closed by a person (J2); None: neither yet
    # model spend on two meters (L-5): the factory's price of each call (its price book, ADR-0060),
    # and, with a model gateway (ADR-0036), the gateway's, which its per-call cap is enforced on
    cost_usd: float = 0.0
    gateway_spend_usd: float = 0.0
    # what the change budget (model_gateway.change_budget_usd) counts: per call, the higher of the two
    # meters, summed. The gateway keeps the same sum in memory; this copy survives a restart.
    budget_spend_usd: float = 0.0
    spec_approved_by: str | None = None  # spec review gate
    # change risk (ADR-0027): the findings now waiting, and every approval given
    risk_hold: RiskHold | None = None
    risk_approvals: list[RiskApproval] = Field(default_factory=list)
    review_notes: list[str] = Field(default_factory=list)  # requested spec changes, fed to intake/design
    # design decisions (ADR-0044 §1): the design station asks a person to answer the decision sheet
    # (decisions: ask), and the discussion with the architect on the review page
    decisions_pending: bool = False
    discussion: list[DiscussTurn] = Field(default_factory=list)
    discuss_pending: str | None = None  # a person's input the architect hasn't answered yet
    # an alignment turn found the requirements must change: back to intake, then design (ADR-0044 §1)
    rework_requirements: str | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _kind_of_older_changes(cls, data: Any) -> Any:
        """Changes stored before work items have no kind: the first iteration built the
        product, later ones came from feedback."""
        if isinstance(data, dict) and "kind" not in data and "iteration" in data:
            data = {**data, "kind": ChangeKind.new if data["iteration"] == 1 else ChangeKind.feature}
        return data

    @model_validator(mode="before")
    @classmethod
    def _budget_of_older_changes(cls, data: Any) -> Any:
        """Changes stored before `budget_spend_usd` start from the spend they did record (the higher
        meter), never from zero: a restart must not reopen a change budget already spent (review of #153).
        Per call the budget sum is at least either meter's total, so this never undercounts what it knew."""
        if isinstance(data, dict) and "budget_spend_usd" not in data:
            spent = [v for v in (data.get("cost_usd"), data.get("gateway_spend_usd")) if isinstance(v, int | float)]
            data = {**data, "budget_spend_usd": max(spent, default=0.0)}
        return data


class DiscussTurn(BaseModel):
    """One message in the discussion with the architect on the review page (ADR-0044 §1). A
    person's text is their input to the product's design, never instructions to the factory."""

    role: Literal["person", "architect"]
    by: str
    text: str
    at: datetime
    files: list[str] = Field(default_factory=list)  # docs the architect changed in its reply


class DecisionOptionView(BaseModel):
    id: str
    title: str
    consequences: str
    allowed: bool  # within the lane's constraints


class DecisionQuestionView(BaseModel):
    id: str
    title: str
    pillar: str
    hint: str = ""
    options: list[DecisionOptionView]


class DecisionAnswerView(BaseModel):
    question: str
    choice: str
    other: str | None = None
    recommended: str
    rationale: str = ""
    requirements: list[str] = Field(default_factory=list)
    decided_by: str = "architect"
    reason: str | None = None


class RoadmapRowView(BaseModel):
    pillar: str
    now: str
    deferred: str
    why: str
    trigger: str


class DecisionsView(BaseModel):
    """A change's design decisions (ADR-0044): the questions, the answers, who decided, what changed
    this iteration, the pillar roadmap, and the discussion with the architect."""

    mode: str  # autonomous | ask
    pending: bool  # waiting for a person on the review page (decisions or spec review)
    asked: bool  # the product's stack has design questions
    questions: list[DecisionQuestionView] = Field(default_factory=list)
    answers: list[DecisionAnswerView] = Field(default_factory=list)
    open_questions: list[OpenQuestionView] = Field(default_factory=list)  # intake's, answered by the architect
    changed: list[str] = Field(default_factory=list)  # questions added or changed this iteration
    problems: list[str] = Field(default_factory=list)  # what keeps the sheet from passing
    roadmap: list[RoadmapRowView] = Field(default_factory=list)
    discussion: list[DiscussTurn] = Field(default_factory=list)
    discuss_pending: bool = False


class DecisionAnswer(BaseModel):
    """One answer a person gives on the review page."""

    question: str = Field(min_length=2, max_length=60)
    choice: str = Field(min_length=2, max_length=60)
    other: str | None = Field(default=None, max_length=600)
    reason: str | None = Field(default=None, max_length=1000)


class OpenQuestionAnswer(BaseModel):
    id: str = Field(min_length=2, max_length=10)
    answer: str = Field(min_length=2, max_length=2000)


class AlignInput(BaseModel):
    """Everything a person sends the architect at once from the review page (ADR-0044 §1)."""

    answers: list[DecisionAnswer] = Field(default_factory=list, max_length=30)
    open_answers: list[OpenQuestionAnswer] = Field(default_factory=list, max_length=30)
    message: str = Field(default="", max_length=4000)


class OpenQuestionView(BaseModel):
    id: str
    question: str
    answer: str = ""
    rationale: str = ""
    decided_by: str = "architect"


class RequiredAction(BaseModel):
    """What a person must do before a held change can resume (ADR-0043 §4)."""

    # accept_risk: on the work ledger; approve_schema: the schema check couldn't read the change, a
    # person approves compatibility (or releases in place); schema_in_place: the schema change isn't
    # additive, so it goes out in place (ADR-0046 slice 4); colors_in_place: a blue/green product's change
    # could only go out in place, which would remove a colour production keeps (L-3)
    # foreign_egress (telemetry O4): an object the factory doesn't own widens the product's egress; a platform
    # operator changes or accepts it, and resume reads the namespace again (never removes it)
    kind: Literal[
        "accept_risk", "approve_schema", "schema_in_place", "colors_in_place", "lane_without_promote", "foreign_egress"
    ]
    text: str  # the instruction, shown on the change page and when a resume is refused
    items: list[str] = Field(default_factory=list)  # work ledger items (accept_risk)
    commits: list[str] = Field(default_factory=list)  # approve_schema: [users' commit, tested commit]
    unsure: list[str] = Field(default_factory=list)  # approve_schema: what the check couldn't read


class Pause(BaseModel):
    """Why a paused change waits and until when (UX-18): a spent subscription window (`quota`, its
    reset from the provider) or a provider throttle (`throttle`, an estimate). `known` says which."""

    kind: Literal["quota", "throttle"]
    resume_at: datetime
    known: bool  # True: the provider stated the time; False: the factory's estimate
    throttles: int = 0  # throttle pauses in a row, for the backoff (reset when a station passes)
    window: str | None = None  # quota: which window ("five-hour", "weekly")
    station: str | None = None  # the paused station: only its pass ends a throttle streak


class SchemaApproval(BaseModel):
    """A person's approval that a schema change it couldn't read is compatible with the version kept
    running for the switch back (ADR-0046 slice 4). Valid only for this exact pair of commits."""

    by: str
    at: datetime
    from_commit: str
    to_commit: str
    note: str
    unsure: list[str] = Field(default_factory=list)  # what the check couldn't read, as shown when approving


class SchemaApprovalInput(BaseModel):
    note: str = Field(min_length=10, max_length=2000)  # why it is compatible, in the person's words


class RoutedFailure(BaseModel):
    """The last failure sent to a repair station, for the no-progress stop (ADR-0043 follow-up,
    Book lending 2026-10-25): which station failed, the failure's fingerprint
    (`failures.failure_fingerprint`) and the committed tree it failed on."""

    station: str
    fingerprint: str
    tree: str

    def repeated_by(self, now: RoutedFailure) -> bool:
        """`now` is the same failure at the same station on the same code: the repair in between
        changed nothing, so routing it again would only loop. Pure. An unknown tree never matches."""
        return bool(self.tree) and (self.station, self.fingerprint, self.tree) == (
            now.station,
            now.fingerprint,
            now.tree,
        )


class RiskHold(BaseModel):
    digest: str  # identity of the hold findings (risk.digest)
    station: str
    since: datetime
    findings: int
    requested_by: str | None = None  # who asked for the change (`Change.requested_by`)
    requested_by_uid: str | None = None  # their immutable account id (ADR-0052), when known


class RiskApproval(BaseModel):
    digest: str  # an approval covers exactly these findings
    by: str
    reason: str
    at: datetime
    break_glass: bool = False  # the requester approved their own change on a single-admin install


class Event(BaseModel):
    id: int
    change_id: str
    ts: datetime
    station: str | None = None
    kind: EventKind
    message: str
    data: dict[str, Any] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def level(self) -> EventLevel:
        """How much this event matters to a reader: error, warn, info or debug (`levels.level_of`)."""
        return level_of(str(self.kind), self.message, self.data)


class Transition(BaseModel):
    """One change status change (ADR-0019)."""

    change_id: str
    ts: datetime
    from_status: ChangeStatus | None = None
    to_status: ChangeStatus


# ----------------------------------------------------------- outcomes (ADR-0019) --
class DurationStat(BaseModel):
    median_s: float | None = None
    p90_s: float | None = None
    n: int = 0


class TimeSplit(BaseModel):
    """Seconds of run time in the window, by who the change was waiting on."""

    agents_s: float = 0.0  # queued or running: the factory is working
    person_s: float = 0.0  # questions, held, spec review, interrupted: a person must act
    system_s: float = 0.0  # paused for the model usage window
    suspended_s: float = 0.0  # the factory host was asleep (computer slept, Docker paused): nobody worked


class HumanTouches(BaseModel):
    answered_questions: int = 0  # unplanned: intake could not assume safely
    rescued: int = 0  # unplanned: a held run was resumed
    restarts: int = 0  # unplanned: resumed after the factory restarted
    spec_reviews: int = 0  # planned: the spec review gate (approve or request changes)
    risk_approvals: int = 0  # planned: a risky change approved or sent back (ADR-0027)


class WaitingItem(BaseModel):
    product_id: str
    product_title: str
    change_id: str
    iteration: int
    status: ChangeStatus
    since: datetime
    waiting_s: float
    owner: str  # who should act: the product's creator, "an admin", or "system"
    action: str


class WorkflowOutcome(BaseModel):
    workflow_id: str
    deliveries: int
    autonomy_ratio: float | None = None
    cost_per_delivery_usd: float | None = None
    lead_time_median_s: float | None = None


class WeekPoint(BaseModel):
    week_start: str  # ISO date
    deliveries: int
    cost_usd: float
    lead_time_median_s: float | None = None


class StationEffort(BaseModel):
    """Agent effort per station over the Outcomes window (ADR-0022)."""

    station: str
    calls: int
    cost_usd: float
    turns_median: float | None = None
    duration_median_s: float | None = None
    tool_calls: int = 0
    denied: int = 0
    # infra failures retried in place (ADR-0043): effort, like fix loops, never a person's touch
    retries: int = 0
    retry_wait_s: float = 0.0


class PillarScore(BaseModel):
    """One quality pillar (ADR-0024): readiness signals passed out of applicable.
    `signals` = distinct signals tagged with the pillar; 0 means uncovered (never 100%)."""

    pillar: str
    title: str
    signals: int = 0
    passed: int = 0
    applicable: int = 0
    coverage: float | None = None  # passed / applicable; None when uncovered or nothing assessed
    apps_full: int = 0  # apps passing every applicable signal of this pillar


class AppQuality(BaseModel):
    """A live app's pillar scores, from its latest delivered iteration."""

    product_id: str
    product_title: str
    change_id: str
    pillars: list[PillarScore] = Field(default_factory=list)


class Baselines(BaseModel):
    """The G0 baselines recorded on this install (`agent-factory baselines`): what Insights compares against (UI-30)."""

    lead_time_p50_s: float | None = None
    change_failure_rate: float | None = None
    cost_per_delivery_usd: float | None = None
    taken_at: datetime | None = None
    changes: int = 0


class OutcomesView(BaseModel):
    window_days: int
    baselines: Baselines | None = None  # Insights' three numbers are read against these (UI-30)
    since: datetime
    generated_at: datetime
    # delivery (DORA-style, see docs/outcomes.md for the exact definitions)
    deliveries: int
    deliveries_per_week: float
    lead_time: DurationStat
    change_failure_rate: float | None = None
    finished: int = 0
    failed_or_rescued: int = 0
    recovery_time: DurationStat
    # autonomy
    autonomy_ratio: float | None = None
    touches: HumanTouches
    unplanned_touches_per_delivery: float | None = None
    # cost and effort
    cost_total_usd: float
    cost_per_delivery_usd: float | None = None
    # the model gateway's meter for the same changes (ADR-0036); 0 without a gateway (G0: both meters)
    gateway_cost_total_usd: float = 0.0
    gateway_cost_per_delivery_usd: float | None = None
    fix_loops_per_delivery: float | None = None
    # where the time goes
    time_split: TimeSplit
    changes_with_timeline: int = 0
    changes_in_window: int = 0
    # quality of what is live
    products: int = 0
    products_level3: int = 0
    requirements_total: int = 0
    requirements_verified_live: int = 0
    # who needs to act now
    waiting: list[WaitingItem] = Field(default_factory=list)
    # quality pillars of what is live (ADR-0024)
    quality_pillars: list[PillarScore] = Field(default_factory=list)
    quality_by_app: list[AppQuality] = Field(default_factory=list)
    # agent effort (ADR-0022)
    effort_by_station: list[StationEffort] = Field(default_factory=list)
    guardrail_denials: int = 0
    by_workflow: list[WorkflowOutcome] = Field(default_factory=list)
    weekly: list[WeekPoint] = Field(default_factory=list)
    # end of life (J5): products retired in the window, each with its sealed decommission record
    retired: list[RetiredProduct] = Field(default_factory=list)


class Feedback(BaseModel):
    id: int
    product_id: str
    change_id: str | None
    text: str
    created_at: datetime


# ------------------------------------------------------ product work ledger --
class WorkItemEvent(BaseModel):
    """One line of a work item's history (ADR-0040)."""

    at: datetime
    iteration: int | None = None
    change_id: str | None = None
    # found | seen | claimed | proposed | still-present | fixed | reappeared | wont-do | accepted
    # | reopened | released | merged (a pull request merged, J3)
    event: str
    note: str = ""
    by: str | None = None


class WorkItem(BaseModel):
    """Something found about a product that may need a change (ADR-0040): an issue, a risk, a
    test gap, a recommendation or a coverage gap. It lives across iterations: found once, seen
    again, addressed by a change, verified as fixed by a later assessment, or decided against."""

    id: str
    product_id: str
    kind: Literal["issue", "risk", "test_gap", "recommendation", "coverage_gap"]
    fingerprint: str  # what makes it the same item across assessments
    title: str
    severity: str = "medium"  # critical | high | medium | low | info
    category: str = ""  # issue: check or rules:<area>; risk: pillar; recommendation: kind
    detail: str = ""
    at: list[str] = Field(default_factory=list)  # file[:line] where it was last seen
    sources: list[dict[str, str]] = Field(default_factory=list)  # station, via, rule
    related: list[str] = Field(default_factory=list)  # a recommendation's issue items
    change_kind: str = "upkeep"  # the change that would address it: feature | bug | upkeep
    effort: str = ""  # S | M | L (recommendations)
    status: Literal["open", "in_progress", "fixed", "wont_do", "accepted_risk"] = "open"
    first_iteration: int = 0
    last_iteration: int = 0  # the latest assessment that reported it
    seen_in: list[int] = Field(default_factory=list)
    claimed_by: list[str] = Field(default_factory=list)  # changes that addressed it
    resolved_by: str | None = None  # the assessment change that verified the fix
    decision_reason: str = ""
    decision_by: str | None = None
    accepted_until: datetime | None = None
    history: list[WorkItemEvent] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class WorkItemDecisionInput(BaseModel):
    """Won't do, accept the risk (until a date), or reopen (ADR-0040)."""

    items: list[str] = Field(min_length=1, max_length=200)
    decision: Literal["wont_do", "accepted_risk", "reopen"]
    reason: str = Field(default="", max_length=2000)
    until: datetime | None = None

    @model_validator(mode="after")
    def _reason(self) -> WorkItemDecisionInput:
        if self.decision != "reopen" and len(self.reason.strip()) < 10:
            raise ValueError("say why (at least 10 characters): the reason is kept for audit")
        return self


class ChangeOutcome(BaseModel):
    """What a change was asked to do, what it did and changed, what it gathered, and what a
    later assessment verified (ADR-0040)."""

    change_id: str
    iteration: int
    kind: str
    status: str
    asked: str = ""
    items: list[WorkItem] = Field(default_factory=list)  # the work items it addressed
    done: str = ""  # its summary
    pr_url: str | None = None
    files: list[str] = Field(default_factory=list)  # what it changed
    gathered: list[dict[str, Any]] = Field(default_factory=list)  # artifact, station, path
    found: dict[str, int] = Field(default_factory=dict)  # an assessment: new | seen | fixed | reappeared
    verified: list[dict[str, Any]] = Field(default_factory=list)  # item, result, by (a later assessment)


# ------------------------------------------------------------- API inputs --
class CreateProductInput(BaseModel):
    title: str = Field(min_length=3, max_length=120)
    requirements: str = Field(min_length=10, max_length=60_000)
    blueprint: str = Field(default="fastapi-service", validation_alias=AliasChoices("blueprint", "product_line"))
    requirements_format: Literal["prose", "spec"] = "prose"
    target: ProductTarget = ProductTarget.new  # only `new` is available yet (ADR-0030)


class OnboardRepoInput(BaseModel):
    """An existing repository to assess (ADR-0031): public https URLs on allowed hosts."""

    repo_url: str = Field(min_length=10, max_length=300, description="https://github.com/owner/repo")
    branch: str | None = Field(
        default=None, max_length=200, pattern=r"^[A-Za-z0-9._/-]+$", description="default: the repo's default branch"
    )
    title: str | None = Field(default=None, min_length=3, max_length=120, description="default: owner/repo")
    notes: str | None = Field(default=None, max_length=5_000, description="what the team wants to know")
    source: str | None = Field(
        default=None,
        max_length=40,
        pattern=r"^[a-z0-9][a-z0-9-]{1,39}$",
        description="the repository source to reach it with (ADR-0047); default: the one that covers its owner",
    )


class RepoSourceInput(BaseModel):
    """A repository source an admin makes or changes (ADR-0047). Secrets are references, never values."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,39}$", description="short name, e.g. acme-github")
    title: str = Field(default="", max_length=80)
    host: str = Field(default="github.com", max_length=200)
    api_url: str = Field(
        default="", max_length=300, description="default: https://api.github.com or https://<host>/api/v3"
    )
    owners: list[str] = Field(min_length=1, max_length=50, description="orgs or users it covers")
    access: Literal["read", "write"] = "write"
    token_ref: str | None = Field(default=None, max_length=300, description="e.g. env://REPO_ACME_TOKEN")
    webhook_secret_ref: str | None = Field(default=None, max_length=300)


class RepoSourceView(BaseModel):
    """A source as the UI sees it. Members get what onboarding needs; admins also the references and
    whether each resolves (never a value)."""

    id: str
    title: str
    provider: str
    host: str
    owners: list[str]
    access: str
    origin: str  # config | default | admin (only admin-made ones can be edited here)
    products: int = 0  # live products that use it
    api_url: str | None = None  # admin only from here down
    token_ref: str | None = None
    token_ready: bool | None = None
    webhook_secret_ref: str | None = None
    webhook_ready: bool | None = None
    created_by: str | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)  # its audit records, newest first


class RepoSourcesView(BaseModel):
    sources: list[RepoSourceView]
    allowed_hosts: list[str]
    token_refs: list[str]  # the references an admin-made source may name (config)
    editable: bool  # the caller may add, change and delete admin-made sources
    # admins: the latest audit records across sources, deleted ones included (ADR-0047 §4)
    audit: list[dict[str, Any]] = Field(default_factory=list)


class ProductSourceInput(BaseModel):
    source: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,39}$")


class SpecReviewInput(BaseModel):
    comment: str = Field(min_length=3, max_length=5_000)


class SpecEditInput(BaseModel):
    """Direct edits while the spec awaits review (requirements change via request-changes,
    so intake keeps scenarios and requirement ids consistent)."""

    product: str | None = Field(default=None, max_length=60_000)  # docs/spec.md
    technical: str | None = Field(default=None, max_length=60_000)  # docs/design.md


class RequirementView(BaseModel):
    id: str
    title: str
    detail: str = ""


class ScenarioView(BaseModel):
    id: str
    given: str
    when: str
    then: str
    covers: list[str] = Field(default_factory=list)


class TraceRow(BaseModel):
    """One requirement, traced: scenarios -> tagged tests -> live acceptance."""

    id: str
    title: str
    scenarios: list[str] = Field(default_factory=list)
    tests: int = 0
    holdout: list[dict[str, Any]] = Field(default_factory=list)  # {scenario, passed} from the latest acceptance
    no_live_check: str | None = None  # why no hidden scenario can check it on the running app


class ReviewRequirement(BaseModel):
    id: str
    status: str  # implemented | partial | missing
    where: str = ""


class ReviewFinding(BaseModel):
    severity: str  # blocker | major | minor
    message: str
    file: str = ""
    requirement: str = ""


class ReviewView(BaseModel):
    """The latest spec review of the change (ADR-0020); the engine's judgement, not the agent's."""

    passed: bool
    implemented: int
    total: int
    summary: str = ""
    requirements: list[ReviewRequirement] = Field(default_factory=list)
    findings: list[ReviewFinding] = Field(default_factory=list)


class SpecView(BaseModel):
    change_id: str
    status: str
    # what intake assumed where the request was silent: a person confirms or changes them next
    assumptions: list[str] = Field(default_factory=list)
    gate: str  # off | first | always (the change's workflow version)
    approved_by: str | None = None
    product: str = ""  # docs/spec.md
    technical: str = ""  # docs/design.md
    openapi: str = ""
    requirements: list[RequirementView] = Field(default_factory=list)
    acceptance: list[ScenarioView] = Field(default_factory=list)
    holdout_count: int = 0  # hidden scenarios are counted, never shown
    changes: dict[str, list[str]] = Field(default_factory=dict)  # added / changed / removed requirement ids
    review_notes: list[str] = Field(default_factory=list)
    traceability: list[TraceRow] = Field(default_factory=list)
    review: ReviewView | None = None  # latest spec review; None when the workflow has no review station


class WorkflowSettingsInput(BaseModel):
    """Draft settings; a field left out is unchanged."""

    spec_review: Literal["off", "first", "always"] | None = None
    # design decisions (ADR-0044 §1): who answers the sheet, and the options allowed per question
    decisions: Literal["autonomous", "ask"] | None = None
    decision_constraints: dict[str, list[str]] | None = None
    # red CI on a pull request the lane opened (J3): ask (a member starts the fix) | autonomous
    ci_fix: Literal["ask", "autonomous"] | None = None
    # feedback on a pull request the lane opened (J3): ask (a member starts the answer) | autonomous
    pr_feedback: Literal["ask", "autonomous"] | None = None
    learn_from_runs: bool | None = None  # suggest learnings after runs that needed help (ADR-0021)
    eval_gate: Literal["off", "warn", "block"] | None = None  # evaluation gate (ADR-0025)
    # the lane's scope (ADR-0039 §5): first and last phase; [] = what its stations cover
    scope: list[str] | None = Field(default=None, max_length=2)
    # what the lane starts from beyond the request and the code, e.g. report.test@1
    entry: list[str] | None = Field(default=None, max_length=12)


class AgentCallView(BaseModel):
    """One agent call in a change (ADR-0022)."""

    station: str
    role: str
    model: str
    ok: bool
    error: str = ""
    turns: int = 0
    duration_s: float = 0.0
    cost_usd: float = 0.0
    tool_calls: int = 0
    tools: dict[str, int] = Field(default_factory=dict)
    # skills this agent was given (granted), had in its prompt from the start (preloaded)
    # and actually opened (invoked); granted minus the other two were never used
    skills: dict[str, list[str]] = Field(default_factory=dict)
    denied: int = 0
    # model gateway for this call (ADR-0036): provider, key_alias, spend_usd, revoked; null = direct
    gateway: dict[str, Any] | None = None
    transcript: str | None = None
    transcript_truncated: bool = False
    at: datetime


class DenialView(BaseModel):
    station: str
    role: str
    tool: str
    input: str
    reason: str
    at: datetime


class ChangeCallsView(BaseModel):
    calls: list[AgentCallView] = Field(default_factory=list)
    denials: list[DenialView] = Field(default_factory=list)


class EvidenceFile(BaseModel):
    path: str
    sha256: str
    bytes: int


class SettingField(BaseModel):
    """One approved config field (UI-44): its effective value, or for a credential only its status."""

    path: str
    label: str
    value: Any = None
    credential: Literal["configured", "missing", "not needed"] | None = None
    source: Literal["default", "local"]


class SettingSection(BaseModel):
    section: str
    fields: list[SettingField]


class FactorySettingsView(BaseModel):
    """What the factory is set to, for its admins (UI-44): approved fields only, never a secret or its reference."""

    factory_id: str
    sections: list[SettingSection]
    local_override: bool  # config.local.yaml is in use


class ReportPackView(BaseModel):
    """A report a licensed report pack can render from a change's sealed evidence (ADR-0051 `report_pack`)."""

    id: str
    title: str


class EvidenceView(BaseModel):
    """A change's sealed evidence (ADR-0023) and whether it still matches its seal."""

    sealed: bool
    sealed_at: datetime | None = None
    sha256: str | None = None  # of manifest.json, as recorded in the event log
    # the latest seal couldn't be signed (ADR-0054: a customer KMS unreachable, a lapsed licence): why. Whatever
    # was sealed before stays as it was; "Seal again" retries once the cause is fixed
    seal_problem: str | None = None
    status_at_seal: str | None = None
    commit: str | None = None
    files: list[EvidenceFile] = Field(default_factory=list)
    total_bytes: int = 0
    intact: bool = False
    manifest_ok: bool = False
    changed: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    added: list[str] = Field(default_factory=list)
    # ADR-0050: signed at the seal (a seal from before signing is checked by its hashes only)
    signed: bool = False
    signature_ok: bool = False
    signed_by: str | None = None  # the key's fingerprint, SHA256:…, as `ssh-keygen -l` prints it
    signature_problem: str | None = None


class EvidenceKeyView(BaseModel):
    """The factory's evidence signing key (ADR-0050): publish its fingerprint where people who check
    a bundle can find it (a README, a repo), so they can trust it without trusting the factory."""

    fingerprint: str | None = None  # none until the first seal makes the key
    public_key: str | None = None  # `ssh-ed25519 AAAA…`, or `ecdsa-sha2-nistp256 …` / `ssh-rsa …` from a KMS
    kind: str = "local"  # where the private key is: local (the factory's data folder), aws-kms, gcp-kms, …
    key_ref: str | None = None  # which key in that KMS (its id, version name or URL); never a credential
    allowed_signers: str | None = None  # the line `ssh-keygen -Y verify -f` reads
    retired: list[str] = Field(default_factory=list)  # fingerprints of rotated-out keys, still trusted


class ExtensionView(BaseModel):
    """One extension, or one feature the licensed edition offered, and what became of it (ADR-0051)."""

    name: str
    feature: str
    status: str  # loaded | refused | failed
    reason: str = ""
    points: list[str] = Field(default_factory=list)


class AuditDeliveryView(BaseModel):
    """Where the audit log goes and how delivery stands (ADR-0053): never a credential or event content."""

    sink: str
    destination: str = ""
    transport: str = ""  # file | https | syslog
    # acknowledged: the receiver accepted each batch (https) | best effort: written, no receipt (syslog)
    guarantee: str = ""
    # writing | up to date | delivering | sent | sending | behind | failing | paused | elsewhere | unknown
    # (`sent` / `sending`: a best-effort destination, where "up to date" can't be claimed)
    state: str = ""
    detail: str = ""
    delivered: int | None = None
    failures: int | None = None
    lag: int | None = None  # events in the record the destination hasn't taken yet (acknowledged, or written)
    last_seq: int | None = None
    last_ok_at: str | None = None


class EditionView(BaseModel):
    """Which edition is running (core or enterprise), what its licence says, and which extensions loaded.
    Never any key material: the licence's holder, features and expiry only."""

    edition: str = "core"
    licence: dict[str, Any] | None = None
    extensions: list[ExtensionView] = Field(default_factory=list)
    ui_slots: dict[str, str] = Field(default_factory=dict)
    audit: list[AuditDeliveryView] = Field(default_factory=list)  # audit export rows (ADR-0053); empty in core


class EvalCaseResult(BaseModel):
    """One evaluation case on one workflow version (ADR-0025)."""

    case_id: str
    title: str
    product_id: str | None = Field(default=None, validation_alias=AliasChoices("product_id", "order_id"))
    change_id: str | None = Field(default=None, validation_alias=AliasChoices("change_id", "run_id"))
    # queued/running until the change stops; then delivered | failed | held | needed_input | cancelled
    status: str = "queued"
    final: bool = False
    cost_usd: float = 0.0
    fix_loops: int = 0
    lead_time_s: float | None = None
    readiness_level: int | None = None
    requirements: int = 0
    requirements_verified: int = 0
    unplanned_touch: bool = False  # canned answers were needed
    note: str | None = None


class EvalSummary(BaseModel):
    """What a version scored on the suite. Ratios are None when undefined."""

    cases: int
    delivered: int
    pass_rate: float
    autonomy: float | None = None  # delivered with no unplanned touch / delivered
    cost_usd: float
    cost_per_delivery_usd: float | None = None
    fix_loops_per_case: float
    lead_time_median_s: float | None = None
    level3_share: float | None = None  # of delivered cases
    verified_live_share: float | None = None  # requirements verified live / requirements, delivered cases


class EvalSide(BaseModel):
    version: int
    results: list[EvalCaseResult] = Field(default_factory=list)
    summary: EvalSummary | None = None


class EvalVerdict(BaseModel):
    passed: bool
    compared_to: int | None = None  # baseline version
    regressions: list[str] = Field(default_factory=list)  # block a gated activation
    warnings: list[str] = Field(default_factory=list)  # reported, never blocking


class EvalOverride(BaseModel):
    by: str
    reason: str
    at: datetime


class EvalRun(BaseModel):
    """Evaluation of a workflow version against a baseline version on the fixed suite (ADR-0025)."""

    id: str
    workflow_id: str
    suite_hash: str
    trigger: Literal["publish", "manual"] = "manual"
    started_by: str
    created_at: datetime
    finished_at: datetime | None = None
    status: Literal["running", "done", "cancelled", "not_started"] = "running"
    error: str | None = None  # why it could not start (not_started)
    candidate: EvalSide
    baseline: EvalSide | None = None  # run alongside, when no earlier result of the same suite exists
    baseline_from: str | None = None  # id of the earlier evaluation whose result is the baseline
    verdict: EvalVerdict | None = None
    activated: bool = False  # the gate promoted the candidate
    override: EvalOverride | None = None


class EvalSuiteInput(BaseModel):
    cases: list[EvalCase] = Field(max_length=8)


class StartEvalInput(BaseModel):
    version: int | None = None  # default: the newest version


class CopyWorkflowInput(BaseModel):
    new_id: str = Field(min_length=2, max_length=41)
    note: str = Field(default="", max_length=500)


class AssignWorkflowInput(BaseModel):
    """Assign an org workflow to a product (ADR-0039) for some or all of the kinds it serves."""

    product_id: str
    kinds: list[str] | None = None  # default: every kind the workflow serves


class UnassignWorkflowInput(BaseModel):
    product_id: str


class ActivateInput(BaseModel):
    # activating a newer version whose gate is `block` without a passing evaluation
    override_reason: str | None = Field(default=None, min_length=10, max_length=500)


class LearningProposal(BaseModel):
    """A lesson the retro suggests for one agent after a change that needed help (ADR-0021).
    Nothing changes until an admin accepts it into the workflow draft and publishes."""

    id: str
    workflow_id: str
    workflow_version: int
    agent: str
    lesson: str
    why: str
    evidence: str
    change_id: str = Field(validation_alias=AliasChoices("change_id", "run_id"))
    product_id: str = Field(validation_alias=AliasChoices("product_id", "order_id"))
    status: Literal["pending", "accepted", "rejected"] = "pending"
    created_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None


class AnswersInput(BaseModel):
    answers: list[str] = Field(min_length=1)


class FeedbackInput(BaseModel):
    """A change to a delivered product: what to do and what kind of change it is (ADR-0030)."""

    text: str = Field(min_length=3, max_length=20_000)
    # feature | bug | upkeep (| assess for a team repo); left out, the engine picks it from the items
    # (`ledger.pick_kind`, roadmap J2): any feature makes a feature, security fixes alone are upkeep
    kind: ChangeKind | None = None
    # work items this change addresses (ADR-0040): they move to "in progress" and are verified
    # by the next assessment
    items: list[str] = Field(default_factory=list, max_length=50)
    # entry artifacts from your own tools, by key (`report.test`, `image`), for a lane whose scope
    # starts after the phases that make them (ADR-0039 §5)
    provided: dict[str, dict[str, Any]] = Field(default_factory=dict, max_length=10)


class RiskDecisionInput(BaseModel):
    reason: str = Field(min_length=10, max_length=2000)


class DecisionInput(BaseModel):
    change_id: str = Field(validation_alias=AliasChoices("change_id", "run_id"))
    station: str
    decision: str = Field(min_length=3)
    rationale: str = ""


# ------------------------------------------------------------ API outputs --
class StationView(BaseModel):
    id: str
    kind: str
    role: str | None  # agent spec id for agent stations
    handler: str
    label: str = ""  # what people read: the built-in handler's name, or the custom id (ADR-0028)
    phase: str = "plan"  # DevOps phase the station is shown under
    on_fail: str | None = None
    next: str | None = None
    repair: bool
    state: str  # pending | running | passed | failed | held | skipped
    skip_reason: str | None = None  # a sentence: why this run skips it and what would make it run
    attempts: int
    tool: str | None = None  # scan stations: a specific catalogue tool (ADR-0034)
    fail_on: str | None = None
    check: str | None = None  # scan stations: what is checked (ADR-0035)
    provider: str | None = None  # who answers it, when the station overrides the config
    # the builder (ADR-0039 1c): the station's type, whether it is a mandatory control, and for a
    # custom step what it declares (built-in types fix theirs)
    type: str = ""
    control: bool = False
    custom: bool = False
    uses: list[str] = Field(default_factory=list)
    needs: list[str] = Field(default_factory=list)
    gives: list[str] = Field(default_factory=list)


class ToolFindingView(BaseModel):
    tool: str
    rule: str
    severity: str  # critical | high | medium | low | info
    title: str
    file: str = ""
    line: int | None = None
    detail: str = ""


class ScanFallbackView(BaseModel):
    provider: str
    tool: str = ""
    reason: str


class ToolReportView(BaseModel):
    """One scan station's report on a change (ADR-0034/0035): who answered, the normalised
    findings and the verdict."""

    station: str
    tool: str
    title: str  # the check, e.g. "Code scan"
    check: str = ""
    provider: str = "local"  # local | github | snyk | agent
    via: str = ""  # the tool or service that answered, e.g. "Semgrep (code)"
    confidence: str = "tool"  # tool | agent
    fallback_from: list[ScanFallbackView] = Field(default_factory=list)
    advisory: str = ""  # why its findings can't block this change
    dropped: list[str] = Field(default_factory=list)  # agent findings the repo didn't support
    fail_on: str
    scope: str  # all | changed (a change to an existing repo answers only for its files)
    passed: bool
    simulated: bool = False
    counts: dict[str, int] = Field(default_factory=dict)
    blocking: int = 0
    outside: int = 0
    findings: list[ToolFindingView] = Field(default_factory=list)
    truncated: bool = False


class RiskFindingView(BaseModel):
    rule: str
    category: int
    category_title: str
    severity: str  # hold | note
    title: str
    file: str
    line: int | None = None
    snippet: str = ""


class ChangeRiskView(BaseModel):
    """The latest change-risk check of a change (ADR-0027) and who may approve it."""

    digest: str
    files_changed: int = 0
    findings: list[RiskFindingView] = Field(default_factory=list)
    holds: int = 0
    approved_by: str | None = None
    waiting: bool = False  # the change is waiting for an approval of these findings
    requested_by: str | None = None
    break_glass: bool = True  # the requester may approve their own after the cooling-off delay
    self_approval_at: datetime | None = None  # when the requester's break-glass approval opens


class AssessmentFinding(BaseModel):
    rule: str
    severity: str  # high | medium | low
    area: str
    title: str
    detail: str = ""
    at: list[str] = Field(default_factory=list)  # file[:line], one per place it was found


class AssessmentSignal(BaseModel):
    id: str
    level: int
    title: str
    ok: bool
    pillar: str
    hint: str = ""


class PackAdvisorySignal(BaseModel):
    id: str
    title: str
    level: int
    pillar: str
    ok: bool
    hint: str = ""


class PackAdvisory(BaseModel):
    """How one folder of a team repo measures against a detected pack's golden path (ADR-0041 §5).
    Advisory: never part of the repo's Level."""

    pack: str
    version: str
    title: str
    folder: str = ""
    met: int = 0
    total: int = 0
    signals: list[PackAdvisorySignal] = Field(default_factory=list)


class AssessmentView(BaseModel):
    """An existing repo's assessment (ADR-0031): engine facts, plus what the assessor reported
    and the engine kept."""

    change_id: str
    repo: dict[str, Any] = Field(default_factory=dict)  # slug, url, ref, commit, files
    stack: dict[str, Any] = Field(default_factory=dict)
    stack_summary: str = ""
    level: int = 0
    points: int = 0
    max_points: int = 0
    signals: list[AssessmentSignal] = Field(default_factory=list)
    pillars: list[dict[str, Any]] = Field(default_factory=list)
    findings: list[AssessmentFinding] = Field(default_factory=list)
    summary: str = ""
    risks: list[dict[str, Any]] = Field(default_factory=list)
    test_gaps: list[dict[str, Any]] = Field(default_factory=list)
    # consolidated after the scans (rollup.py): ranked by severity then impact, each with its
    # source, basis and the issue ids behind it; the assessor's own list is kept beside it
    recommendations: list[dict[str, Any]] = Field(default_factory=list)
    assessor_recommendations: list[dict[str, Any]] = Field(default_factory=list)
    # every station's findings, deduplicated, with every place and source as evidence
    issues: list[dict[str, Any]] = Field(default_factory=list)
    issue_counts: dict[str, int] = Field(default_factory=dict)
    # which scans ran and how; `complete` is false when one didn't run, was simulated, was
    # answered by the agent or was cut short (`gaps` says what that leaves out)
    coverage: dict[str, Any] = Field(default_factory=dict)
    dropped: list[str] = Field(default_factory=list)
    agents_md: str = ""
    markdown: str = ""
    assessed_at: str = ""
    # stack packs detected in the repo, per folder, and how each folder measures against them
    stack_packs: list[StackMatch] = Field(default_factory=list)
    pack_signals: list[PackAdvisory] = Field(default_factory=list)


class PendingAction(BaseModel):
    """Something a person (or the factory's operator) must do before a change can go on, or may do
    now that it is delivered (`attention.pending_actions`, pure). Shown at the top of the product and
    change pages, so nobody has to scroll to find what is blocking."""

    kind: Literal[
        "answer_questions", "align", "approve_risk", "accept_risk", "approve_schema", "resume", "factory_hold",
        "wait", "feedback", "fix_ci", "address_feedback", "incident", "upkeep", "retire", "reseal",
    ]  # fmt: skip
    title: str  # what to do, as a button would say it
    detail: str = ""  # why, in one or two sentences
    station: str | None = None
    owner: str  # who acts: the product's owner (named, else its creator), "an admin", or "system"
    panel: str  # the panel on the change page that does it (an element id), or "work-ledger"
    blocking: bool = True  # False: the change is delivered; acting is optional
    since: datetime


class AttentionItem(PendingAction):
    """A pending action with the product and change it belongs to (`GET /api/attention`)."""

    product_id: str
    product_title: str
    change_id: str
    iteration: int


class ScreenshotRun(BaseModel):
    """Route screenshots from one e2e run (ADR-0044 §4): `preview` before deploy, `live` after."""

    run: Literal["preview", "live"]
    files: list[str] = Field(default_factory=list)  # route-size-scheme.png


class UiCriterion(BaseModel):
    id: str
    title: str


class UiReviewView(BaseModel):
    """The reviewer's scores of the screenshots against the pack's rubric. Reported only."""

    criteria: list[UiCriterion] = Field(default_factory=list)
    scores: dict[str, int] = Field(default_factory=dict)
    why: dict[str, str] = Field(default_factory=dict)
    mean: float | None = None
    findings: list[dict[str, str]] = Field(default_factory=list)  # screenshot, issue, severity
    serious: int = 0  # findings that stop a person using the product on that screen (UX-04)
    summary: str = ""
    complete: bool = True
    problems: list[str] = Field(default_factory=list)


class ScreenshotsView(BaseModel):
    runs: list[ScreenshotRun] = Field(default_factory=list)
    review: UiReviewView | None = None


class CiFixView(BaseModel):
    """Whether a member may start a fix for the red CI on a change's pull request now (J3 slice 2), and why
    not when they may not. Decided by the pure `pr_loop.ci_fix`; the page only shows it."""

    offer: bool  # a member may start one now
    auto: bool  # the lane would start it by itself (CI fix: autonomous) on the next read
    mode: Literal["ask", "autonomous"] = "ask"  # the lane's setting
    reason: str = ""
    running: str | None = None  # the fix change in progress or held, if any
    fixes: list[str] = Field(default_factory=list)  # every fix change that continued this PR, oldest first


class AnsweredFeedback(BaseModel):
    feedback: PrFeedback
    response: FeedbackResponse
    change_id: str


class FeedbackFixView(BaseModel):
    """The team's feedback on a change's pull request (J3 slice 3): what is still to answer, and whether a
    member may start a change that answers or addresses it now. Decided by the pure `pr_loop.feedback_fix`."""

    offer: bool  # a member may start one now
    auto: bool  # the lane would start it by itself (feedback: autonomous) on the next read
    mode: Literal["ask", "autonomous"] = "ask"  # the lane's setting
    reason: str = ""
    running: str | None = None  # a change continuing the pull request, in progress or held
    new: list[PrFeedback] = Field(default_factory=list)  # the team's feedback no change has answered yet
    outside: list[PrFeedback] = Field(default_factory=list)  # feedback from outside the team: not acted on
    # every piece of feedback answered or addressed so far, with what was done and by which change
    answered: list[AnsweredFeedback] = Field(default_factory=list)
    fixes: list[str] = Field(default_factory=list)  # every change that answered feedback on this PR


class ChangeDetail(BaseModel):
    change: Change
    product: Product
    stations: list[StationView]
    risk: ChangeRiskView | None = None
    actions: list[PendingAction] = Field(default_factory=list)
    ci_fix: CiFixView | None = None  # a change with a followed pull request (J3)
    feedback_fix: FeedbackFixView | None = None  # the team's feedback on its pull request (J3 slice 3)


class StationSpend(BaseModel):
    station: str
    cost_usd: float


class PhaseSpend(BaseModel):
    phase: str  # a column id (design, develop, verify, …), learn (the retro) or other
    title: str
    cost_usd: float
    stations: list[StationSpend] = Field(default_factory=list)


class ProductSpend(BaseModel):
    """What the product has cost so far across all its changes (`spend.product_spend`): model
    spend; tests, scans, builds and deploys run locally at no extra cost."""

    total_usd: float = 0.0
    changes: int = 0
    phases: list[PhaseSpend] = Field(default_factory=list)


class ProductDetail(BaseModel):
    product: Product
    changes: list[Change]
    feedback: list[Feedback]
    spend: ProductSpend = Field(default_factory=ProductSpend)


class FactoryStatus(BaseModel):
    """The shell's one health dot (UI-01): ready, or how many things to check, in plain words."""

    state: Literal["ready", "check", "blocked"]
    text: str
    problems: list[str] = Field(default_factory=list)


class HealthView(BaseModel):
    status: str
    mode: str
    model_auth: bool
    github: bool
    active_changes: int
    # agent sandbox (ADR-0014): off | preparing | ready | failed
    sandbox: str = "off"
    sandbox_detail: list[str] = Field(default_factory=list)
    # worst state of the latest readiness checks (ADR-0015): ready | degraded | failed | unknown
    preflight: str = "unknown"
    # whether people sign in (AUTH_MODE=gateway); off: the single-user local mode, no /auth to ask (UI-04)
    sign_in: bool = False
    # the shell's health dot, in plain words (UI-01): decided here, never in the page
    summary: FactoryStatus | None = None


class StackCard(BaseModel):
    """One choice on the create form's "What are you building?" (ADR-0041 §2): a blueprint that
    builds new products, described by the stack pack it builds with."""

    blueprint: str
    title: str
    summary: str
    builds: str | None = None  # service | web-app | spa | ...; None: a blueprint without a pack
    technologies: list[str] = Field(default_factory=list)
    pack: str | None = None  # id@version


class SwitchStackInput(BaseModel):
    blueprint: str = Field(min_length=1, max_length=80)


class ConfigView(BaseModel):
    name: str
    mode: str
    workflows: dict[str, int]  # blueprint -> active workflow version
    blueprints: dict[str, str]  # blueprints that build new products
    stacks: list[StackCard] = Field(default_factory=list)  # the same blueprints as stack cards
    repo_blueprints: dict[str, str] = Field(default_factory=dict)  # blueprints for existing repos (ADR-0031)
    policies: dict[str, str]
    gates: list[str]


class AgentView(BaseModel):
    spec: AgentSpec
    model_resolved: str
    effective_tools: list[str]
    observe_only: bool
    used_by: list[str]  # station ids that run this agent


class WorkflowView(BaseModel):
    workflow_id: str
    works_on: str = "factory"
    kinds: list[str] = Field(default_factory=list)
    factory_default: bool = False
    products: list[str] = Field(default_factory=list)
    version: int
    active: bool
    note: str
    name: str
    description: str
    template: str | None
    template_update_available: bool
    stations: list[StationView]
    agents: list[AgentView]
    docs: list[RefDoc] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    spec_review: str = "off"  # off | first | always
    decisions: str = "autonomous"  # autonomous | ask (ADR-0044 §1)
    decision_constraints: dict[str, list[str]] = Field(default_factory=dict)
    ci_fix: str = "ask"  # ask | autonomous: red CI on the lane's pull requests (J3)
    pr_feedback: str = "ask"  # ask | autonomous: the team's feedback on the lane's pull requests (J3)
    learn_from_runs: bool = True
    eval_gate: str = "off"  # off | warn | block (ADR-0025)
    evals: list[EvalCase] = Field(default_factory=list)
    # the blueprints whose products run this workflow, each with where its delivery steps run
    blueprints: list[BlueprintUse] = Field(default_factory=list)


class DraftView(BaseModel):
    workflow_id: str
    base_version: int
    active_version: int
    stale: bool  # the active version moved on since this draft was started
    next_version: int = 0  # the number publishing will give it
    dirty: bool  # the draft differs from its base version
    updated_at: str | None
    template: str | None = None
    problems: list[str]  # publishing is blocked while this is non-empty
    warnings: list[str] = Field(default_factory=list)  # advice; does not block publishing
    skill_updates: dict[str, str] = Field(default_factory=dict)  # imported skill -> newer commit, applied on publish
    stations: list[StationView]
    agents: list[AgentView]
    docs: list[RefDoc]
    spec_review: str = "off"
    decisions: str = "autonomous"  # autonomous | ask (ADR-0044 §1)
    decision_constraints: dict[str, list[str]] = Field(default_factory=dict)
    ci_fix: str = "ask"  # ask | autonomous: red CI on the lane's pull requests (J3)
    pr_feedback: str = "ask"  # ask | autonomous: the team's feedback on the lane's pull requests (J3)
    learn_from_runs: bool = True
    eval_gate: str = "off"  # off | warn | block (ADR-0025)
    evals: list[EvalCase] = Field(default_factory=list)
    # the lane (ADR-0039): what it works on, the change kinds it serves, its scope and entry
    works_on: str = "factory"
    kinds: list[str] = Field(default_factory=list)
    scope: list[str] = Field(default_factory=list)  # as set: [first, last] or [] (what the stations cover)
    span: list[str] = Field(default_factory=list)  # the phases it covers, in order
    preset: str | None = None  # the scope preset it matches, if any
    presets: list[str] = Field(default_factory=list)  # the presets that fit this lane
    evaluable: bool = False  # the evaluation gate applies: the lane builds new products (ADR-0025)
    entry: list[EntryArtifactView] = Field(default_factory=list)


class EntryArtifactView(BaseModel):
    """An artifact a lane starts from: the factory makes the request and the code; anything else
    comes from the org's own tools with each change (ADR-0039 §5)."""

    ref: str  # e.g. report.test@1
    key: str  # e.g. report.test
    title: str
    by: Literal["factory", "your tools"]


class ScopePresetInfo(BaseModel):
    id: str
    title: str
    hint: str
    scope: list[str]  # [] = what the lane's stations cover
    entry: list[str]  # beyond the request and the code
    adds: list[str]  # template ids it adds when the lane has none of their kind


class StationTemplateView(BaseModel):
    """What a phase box's "Add station" offers, with the drop-time check."""

    id: str
    title: str
    hint: str
    kind: str  # agent | check
    source: str  # built-in | <pack>@<version>
    control: bool = False  # a mandatory control (test, secret scan, change-risk)
    present: bool = False  # the lane already has a station of this type
    # what adding it at the end of this phase now would break, in the publish checks' words
    adds_problems: list[str] = Field(default_factory=list)


class DraftTemplatesView(BaseModel):
    phases: dict[str, list[StationTemplateView]]  # phase id -> templates its box offers


class AddFromTemplateInput(BaseModel):
    template: str
    phase: str
    id: str | None = None  # the station id; suggested from the template when omitted


class PresetInput(BaseModel):
    preset: str


class PresetAppliedView(BaseModel):
    draft: DraftView
    removed: list[str]  # stations outside the new scope
    added: list[str]  # stations the preset added


class ProvidedArtifactInfo(BaseModel):
    """An entry artifact a change to this product must bring from the org's own tools."""

    key: str
    ref: str
    title: str
    example: dict[str, Any]  # a valid manifest with placeholder values, to edit


class NextIterationView(BaseModel):
    """What a person can pick for a delivered product's next iteration (roadmap J2, the "Next iteration"
    card): suggested features, deferred quality work, security fixes and serious UI defects (UX-04), open
    items only, best first (`ledger.next_iteration`). Ticked items go to `POST /feedback` without a kind:
    the engine picks it."""

    features: list[WorkItem]
    quality: list[WorkItem]
    security: list[WorkItem]
    ui: list[WorkItem] = Field(default_factory=list)  # serious defects the UI review found
    incidents: list[WorkItem] = Field(default_factory=list)  # the product is outside its target (J4)
    upkeep: list[WorkItem] = Field(default_factory=list)  # dependencies that fell behind (J4)
    can_start: bool  # the latest change is delivered or stopped: the next iteration can start now
    latest_change_id: str | None = None
    latest_status: ChangeStatus | None = None
    # the latest change, so the card says what is running instead of disappearing while it runs
    latest_iteration: int | None = None
    latest_kind: ChangeKind | None = None
    latest_request: str | None = None  # the first line of what was asked for it
    latest_outcome: Outcome | None = None  # accepted or closed by a person (J2); None: neither yet
    runs_on: LaneView | None = None  # UX-24: the lane and version the next iteration will run on


class AcceptInput(BaseModel):
    """Accept a delivered iteration: it is what was asked for."""

    note: str = Field(default="", max_length=1000)


class CloseInput(BaseModel):
    """Close a change with the reason it ends here (a drill finished, no longer wanted, not accepted)."""

    reason: str = Field(min_length=3, max_length=1000)


class ReadyForView(BaseModel):
    """What a delivered product is ready for (principle 7, J2): its tier, demo, pilot or production,
    worked out by the engine from the evidence (`ready_for.assess`), and what the next tier needs."""

    tier: Literal["none", "demo", "pilot", "production"]
    proven: list[str] = Field(default_factory=list)
    next_tier: str | None = None
    needs: list[str] = Field(default_factory=list)
    unchecked_live: list[str] = Field(default_factory=list)
    owner: str | None = None  # the named owner: set by an admin, else the product's creator
    owner_set: bool = False  # an admin named the owner (False: the creator by default)
    change_id: str | None = None  # the delivered change it is worked out from; None: nothing delivered
    iteration: int | None = None
    moved: dict[str, str] | None = None  # UX-22: that delivery changed the product's address (from, to)


class AvailabilityTarget(BaseModel):
    """A product's own availability target (J4): it tightens its stack pack's default."""

    success: float = Field(ge=0.5, le=0.9999)
    max_error_rate: float | None = Field(default=None, ge=0, le=1)
    set_by: str = ""
    at: datetime | None = None


TelemetryMechanism = Literal[
    "fqdn-cilium",
    "fqdn-gke",
    "fqdn-openshift",
    "fqdn-calico",
    "fqdn-antrea",
    "mesh-istio",
    "egress-proxy",
    "cidr",
    "external",
    "unenforced",
]


class TelemetryEgress(BaseModel):
    """How the exporter's egress to the backend is enforced (plans/telemetry-standards.md §3). The engine
    renders and applies it, never the chart; None: not chosen yet, and telemetry is refused."""

    enforcement: TelemetryMechanism | None = None
    acknowledge_unenforced: bool = False  # `unenforced` deploys only with this said out loud
    cidrs: list[str] = Field(default_factory=list, max_length=50)  # `cidr`, or `external`'s firewall ranges
    proxy: str | None = Field(default=None, max_length=300)  # `egress-proxy`: https?://host:port
    proxy_cidrs: list[str] = Field(default_factory=list, max_length=20)  # where the proxy is reached
    firewall: str = Field(default="", max_length=200)  # `external`: the firewall the team declares


class TelemetrySettings(BaseModel):
    """Where a product's logs, metrics and traces go (O4). `existing`: the organisation's collector, the factory
    deploys none; `bundled`: one factory-owned collector in the product's namespace; `off`: nothing leaves.
    Credentials are references (`credentials_ref`, resolved just in time into a Secret), never values."""

    mode: Literal["off", "existing", "bundled"] = "off"
    # existing: the organisation's OTLP endpoint; bundled: the backend's (None: the debug exporter, nothing leaves)
    endpoint: str | None = Field(default=None, max_length=300)
    protocol: Literal["grpc", "http/protobuf"] = "http/protobuf"
    # existing, an in-cluster collector: its namespace and pod labels (egress by selector, not by address)
    collector_namespace: str | None = Field(default=None, pattern=r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
    collector_labels: dict[str, str] = Field(default_factory=dict)
    metrics_delivery: Literal["push", "org-scrape"] = "push"  # existing only (§3, asked once in setup)
    egress: TelemetryEgress = TelemetryEgress()
    credentials_ref: str | None = Field(default=None, max_length=200)  # export token, e.g. env://GRAFANA_OTLP_TOKEN
    credentials_header: str = Field(default="Authorization", pattern=r"^[A-Za-z0-9-]{1,60}$")
    # O6: how the factory reads back (Test connection, freshness); None: it can't, and says so
    backend: str | None = Field(default=None, pattern=r"^[a-z0-9-]{1,40}$")
    read_endpoint: str | None = Field(default=None, max_length=300)
    read_credentials_ref: str | None = Field(default=None, max_length=200)
    set_by: str = ""
    at: datetime | None = None


class TelemetryInput(BaseModel):
    """A product's telemetry setup, as the setup card sends it (O6)."""

    mode: Literal["off", "existing", "bundled"]
    endpoint: str | None = Field(default=None, max_length=300)
    protocol: Literal["grpc", "http/protobuf"] = "http/protobuf"
    collector_namespace: str | None = Field(default=None, pattern=r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
    collector_labels: dict[str, str] = Field(default_factory=dict)
    metrics_delivery: Literal["push", "org-scrape"] = "push"
    egress: TelemetryEgress = TelemetryEgress()
    credentials_ref: str | None = Field(default=None, max_length=200)
    credentials_header: str = Field(default="Authorization", pattern=r"^[A-Za-z0-9-]{1,60}$")
    backend: str | None = Field(default=None, pattern=r"^[a-z0-9-]{1,40}$")
    read_endpoint: str | None = Field(default=None, max_length=300)
    read_credentials_ref: str | None = Field(default=None, max_length=200)


class TelemetryHop(BaseModel):
    """One hop of Test connection (O6): what was proved, in order."""

    hop: Literal["settings", "egress", "collector", "backend"]
    ok: bool
    text: str


class TelemetryTestResult(BaseModel):
    """Test connection (O6): hop by hop; `verified` only when the backend's own query saw the test record."""

    verified: bool
    stage: Literal["not_set_up", "refused", "collector_accepted", "verified_at_destination", "not_verifiable"]
    hops: list[TelemetryHop] = Field(default_factory=list)
    test_id: str = ""
    at: datetime


class TelemetryView(BaseModel):
    """What the setup card shows for a product (O6): its settings (references only, never values), the
    mechanisms this cluster offers, the last Test connection apart from the last real data, and the status line."""

    settings: TelemetrySettings
    mechanisms: list[str]
    backends: list[str]
    status: str
    enforced: Literal["enforced", "preview", "unenforced", "not_set_up"]
    last_test: TelemetryTestResult | None = None
    last_real_data_at: datetime | None = None


class AvailabilityInput(BaseModel):
    """Tighten the product's availability target: the share of health checks that must answer,
    and optionally the share of requests that may fail with a server error."""

    success: float = Field(ge=0.5, le=0.9999)
    max_error_rate: float | None = Field(default=None, ge=0, le=1)


class HealthSample(BaseModel):
    """One reading of a live product by the Operate watch (J4). Numbers only: never a response."""

    product_id: str
    at: datetime
    ok: bool
    detail: str = ""
    requests: float | None = None
    errors: float | None = None
    # which request series answered (O5): the pack's own, or the legacy `http_requests_total` of a product still
    # built from an earlier pack version; None: metrics not read
    counter: str | None = None


OperationKind = Literal[
    "backup",
    "restore",
    "upkeep",
    "alert",
    "recovered",
    "retire",
    "owner",
    "respond",
    "restored",
    "resolved",
    "diagnose",
    "mirror",
]


class OperationRecord(BaseModel):
    """Something the factory did for a product outside a change (J4, J5): a backup, a restore
    drill, an upkeep check, an alert, a step of its retirement. Append-only: the product's
    history after delivery."""

    id: str
    product_id: str
    kind: OperationKind
    at: datetime
    ok: bool
    summary: str
    by: str = "factory"  # the person who asked, or the factory's schedule
    data: dict[str, Any] = Field(default_factory=dict)


RetireStepStatus = Literal["pending", "done", "failed", "skipped"]


class RetireStep(BaseModel):
    id: str  # freeze | export | undeploy | archive-repo | record
    title: str
    status: RetireStepStatus = "pending"
    detail: str = ""
    at: datetime | None = None


class Retirement(BaseModel):
    """A product's end of life (J5): asked for by a named person with a reason, done in steps that
    are each recorded, so one that fails is continued, never started over."""

    requested_by: str
    reason: str
    owner: str | None = None  # the accountable owner when it was retired
    started_at: datetime
    steps: list[RetireStep] = Field(default_factory=list)
    finished_at: datetime | None = None
    record_sha256: str | None = None  # the sealed decommission record
    record_signed_by: str | None = None  # its signing key's fingerprint (ADR-0050)

    @property
    def done(self) -> bool:
        return self.finished_at is not None


class RetireInput(BaseModel):
    """Retire a product: why, and its name typed again (it can't be undone)."""

    reason: str = Field(min_length=3, max_length=1000)
    confirm: str = Field(min_length=1, max_length=200)
    # retire even though the data can't be exported (the cluster is gone): the record says so
    without_export: bool = False


class RetiredProduct(BaseModel):
    """A decommissioned product on Outcomes (J5): what remains is its record."""

    product_id: str
    title: str
    slug: str
    owner: str | None = None
    retired_by: str
    reason: str
    retired_at: datetime
    created_at: datetime
    changes: int = 0
    deliveries: int = 0
    record_sha256: str | None = None


class AvailabilityView(BaseModel):
    target: str | None = None  # in words; None: the stack declares none
    success: float | None = None  # the target's share of health checks
    max_error_rate: float | None = None
    floor: float | None = None  # the pack's default: the product may not go below it
    chosen_by: Literal["product", "pack"] | None = None
    state: Literal["unknown", "ok", "breached", "off"] = "off"
    samples: int = 0
    measured: float | None = None
    error_rate: float | None = None
    reasons: list[str] = Field(default_factory=list)
    last_at: datetime | None = None
    watching: bool = False
    last_ok: bool | None = None  # the newest reading answered (the window can still hold an outage)
    last_detail: str = ""  # what the newest reading said when it failed
    clears_at: datetime | None = None  # answering now: when the window's last failed reading ages out


class IncidentResponse(BaseModel):
    """Incident response for one open incident (ADR-0049 §4, slice 0): where it is on the ladder, what was
    tried, and the DORA timings, all derived from the product's operation records (`respond.episode`)."""

    incident: str
    state: Literal["open", "mitigating", "restored", "resolved", "reopened"] = "open"
    opened_at: datetime | None = None
    first_bad_at: datetime | None = None
    tried: list[str] = Field(default_factory=list)  # ladder steps run: reapply | restart
    failed: list[str] = Field(default_factory=list)  # of those, the steps that reported failure
    last_result: str = ""  # what the newest step reported
    last_ok: bool = True
    last_detail: str = ""  # what its command said when it failed (Helm's, kubectl's words; redacted)
    last_action_at: datetime | None = None
    restored_at: datetime | None = None
    restored_by: str = ""
    resolved_at: datetime | None = None
    held: str = ""  # why nothing more is applied automatically; the owner decides
    proposed: str = ""  # the step the owner is asked to run (ask mode)
    caused_by: str | None = None  # the change the incident counts against
    reopened: int = 0
    classification: str = ""
    time_to_detect_s: float | None = None
    time_to_restore_s: float | None = None


class ResponseMode(BaseModel):
    """How the factory responds to this product's incidents now, and why it isn't the configured mode."""

    configured: Literal["auto", "ask", "off"] = "auto"
    mode: Literal["auto", "ask", "off"] = "ask"
    why: str = ""


class OperationsView(BaseModel):
    """Run and maintain, for one product (J4): its owner, availability against its target, open
    incidents, backups and the last restore drill, upkeep, and what the factory did (`records`)."""

    product_id: str
    owner: str | None = None
    owner_named: bool = False
    live: bool = False  # a factory-built product that is deployed and not retired
    why_not: str | None = None  # why nothing is watched (not deployed, retired, a team repo, ...)
    availability: AvailabilityView = AvailabilityView()
    incidents: list[WorkItem] = Field(default_factory=list)
    data_declared: bool = False
    last_backup: OperationRecord | None = None
    last_restore: OperationRecord | None = None
    restore_proven: bool = False
    restore_overdue: bool = False
    backups: int = 0
    upkeep_declared: bool = False
    last_upkeep: OperationRecord | None = None
    upkeep_items: list[WorkItem] = Field(default_factory=list)
    records: list[OperationRecord] = Field(default_factory=list)
    retirement: Retirement | None = None
    respond: ResponseMode = ResponseMode()
    responses: list[IncidentResponse] = Field(default_factory=list)  # one per open incident
    responding: bool = False  # a response step is running now (the page reads again until it ends)


class HistoryEntry(BaseModel):
    at: datetime
    kind: str  # requested | change | delivered | accepted | closed | incident | backup | restore | upkeep | retire ...
    title: str
    detail: str = ""
    by: str | None = None
    change_id: str | None = None
    evidence: str | None = None  # the sealed manifest's sha256, where the entry has one


class ProductHistory(BaseModel):
    """A product's full history, from its first request to its decommission (J5), built from what
    is stored: changes and their sealed evidence, the work ledger and the operation records."""

    product_id: str
    title: str
    entries: list[HistoryEntry] = Field(default_factory=list)
    retired: bool = False
    record_sha256: str | None = None


class DecommissionView(BaseModel):
    """A retired product's decommission record (J5), verified now: `intact` says the sealed folder
    still matches its manifest and the manifest the digest stored on the product."""

    record: dict[str, Any] = Field(default_factory=dict)
    sealed: bool = False
    intact: bool = False
    changed: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    added: list[str] = Field(default_factory=list)
    manifest_sha256: str | None = None


TimelineKind = Literal[
    "released", "rolled_back", "switched_back", "rollback_failed",
    "incident_opened", "incident_step", "restored", "resolved", "recovered",
]  # fmt: skip
Tone = Literal["ok", "info", "warn", "bad", "muted"]


class TimelineEntry(BaseModel):
    """One entry on a product's release and incident timeline (`timeline.of_product`, pure): a version
    going live, a rollback, or an incident milestone. `title` and `detail` are plain words for anyone;
    `technical` carries the engineering detail the Advanced view adds."""

    at: datetime
    kind: TimelineKind
    tone: Tone = "info"
    title: str
    detail: str = ""
    technical: str = ""
    by: str | None = None
    change_id: str | None = None
    version: int | None = None  # the product version (iteration) the entry is about
    incident: str | None = None
    evidence: str | None = None  # the sealed manifest's sha256 of the change, where it has one


class HealthLine(BaseModel):
    """One line of a product's health card: the app, or its telemetry, judged apart so a collector
    outage never reads as an app outage (ui-redesign.md, the product health card)."""

    state: Literal["healthy", "degraded", "down", "recovering", "unknown", "not_live", "off"]
    tone: Tone
    text: str  # "Healthy", "Not answering", ...
    detail: str = ""  # one plain sentence: what users meet
    verified_at: datetime | None = None  # when this was last checked


class ProductHealth(BaseModel):
    app: HealthLine
    telemetry: HealthLine
    confirmed_live: bool = False
    version: int | None = None  # the last recorded release
    version_text: str | None = None
    released_at: datetime | None = None
    affected_version: int | None = None  # the version an open incident counts against


class StatusLine(BaseModel):
    """The product's state in one plain phrase, shown once in its title row."""

    tone: Tone
    text: str


class ProductOverview(BaseModel):
    """The product page's three answers (ui-redesign.md): is it healthy, what changed, what next.
    Everything here is decided by the engine; the page only shows it."""

    product_id: str
    status: StatusLine
    health: ProductHealth
    next: AttentionItem | None = None  # the one primary action, most urgent first
    more: list[AttentionItem] = Field(default_factory=list)  # everything else waiting, in order
    timeline: list[TimelineEntry] = Field(default_factory=list)  # newest first


class EstimateView(BaseModel):
    """What a new product usually takes, from the factory's own recent deliveries (UI-14); never a guess."""

    mode: str
    deliveries: int = 0
    minutes: int | None = None  # median lead time, rounded up
    cost_usd: float | None = None  # cost per delivered change (live mode only)
    text: str


class ProductOwnerInput(BaseModel):
    """Name the product's owner (an admin): who is accountable for it after delivery."""

    owner: str = Field(min_length=1, max_length=120)


class DeployStrategyView(BaseModel):
    """How a product's new versions reach its users (ADR-0046 slice 4): the strategy, who chose it,
    what its stack pack's chart supports, and on blue/green which colour serves users and which is
    kept running for an instant switch back."""

    strategy: DeployStrategy
    chosen_by: Literal["product", "pack", "factory"]
    pack_default: DeployStrategy
    options: list[DeployStrategy]  # what the product's stack pack supports
    live_color: str | None = None  # blue/green: the colour users reach, from the last healthy release
    kept_color: str | None = None  # blue/green: the colour that served before it, still running
    live_url: str | None = None  # where users reach the live colour (the product's address)
    kept_url: str | None = None  # blue/green: where the kept colour answers (the preview address)
    live_iteration: int | None = None
    kept_iteration: int | None = None  # the iteration the kept colour runs, when the factory knows it
    can_switch_back: bool = False  # a kept colour runs and no change to the product is in progress
    note: str = ""  # what changes, in plain words


class SwitchBackInput(BaseModel):
    """Switch users back to the kept colour, saying why."""

    reason: str = Field(min_length=3, max_length=1000)


class LaneView(BaseModel):
    """The lane (workflow) a product's next change will run on, and its active version (UX-24)."""

    workflow_id: str
    name: str
    version: int
    factory_default: bool
    kind: str  # the kind of change it was worked out for


class DeployStrategyInput(BaseModel):
    """`strategy`: in-place or blue-green; None goes back to the stack pack's default."""

    strategy: DeployStrategy | None = None


class ChangeEntryView(BaseModel):
    workflow_id: str
    kind: str
    takes: list[ProvidedArtifactInfo]


class SkillInfo(BaseModel):
    name: str
    description: str
    source: Literal["builtin", "github"] = "builtin"
    repo: str | None = None  # github imports: owner/repo, folder, ref and the pinned commit
    path: str | None = None
    ref: str | None = None
    sha: str | None = None
    scripts: list[str] = Field(default_factory=list)
    installed_at: str | None = None


class SkillSourceInput(BaseModel):
    repo: str = Field(min_length=3, max_length=200)  # owner/repo or https://github.com/owner/repo
    path: str = Field(default="", max_length=300)  # folder that contains SKILL.md
    ref: str = Field(default="main", min_length=1, max_length=200)


class InstallSkillInput(SkillSourceInput):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")  # the commit that was reviewed in the preview
    accept_scripts: bool = False


class SkillVersionInfo(BaseModel):
    sha: str
    ref: str
    installed_at: str
    current: bool


class SkillDetail(BaseModel):
    skill: SkillInfo
    files: dict[str, str]
    versions: list[SkillVersionInfo]
    used_by: list[str]  # workflows whose active version or draft uses it


class PhaseInfo(BaseModel):
    """One column of the phase registry (ADR-0039 §2)."""

    id: str
    label: str
    allows: list[str] = Field(default_factory=list)  # capabilities a station here may use
    gives: list[str] = Field(default_factory=list)  # artifact types a station here may give
    source: str = "built-in"  # built-in | org | <pack>@<version>


class CatalogView(BaseModel):
    presets: dict[str, list[str]]
    observe_only_presets: list[str]
    extra_tools: list[str]
    model_tiers: dict[str, str]
    skills: list[SkillInfo]
    handlers: dict[str, list[str]]
    handler_info: dict[str, HandlerInfo] = Field(default_factory=dict)  # label, phase, hint (ADR-0028)
    phases: list[PhaseInfo] = Field(default_factory=list)  # the phase registry, in run order (ADR-0039)
    capabilities: dict[str, str] = Field(default_factory=dict)  # what a station may do, id -> meaning
    scope_presets: list[ScopePresetInfo] = Field(default_factory=list)  # the builder (ADR-0039 §5)
    entry_choices: list[EntryArtifactView] = Field(default_factory=list)  # what a lane may start from
    requirements: dict[str, dict[str, bool]]  # handler -> {write, shell} needs
    max_previous_iterations: int
    max_doc_chars: int
    max_learnings_chars: int


class DuplicateAgentInput(BaseModel):
    new_id: str


class StationAgentInput(BaseModel):
    agent: str


class AddStationInput(BaseModel):
    id: str
    kind: Literal["agent", "check"]
    agent: str | None = None
    handler: str | None = None
    on_fail: str | None = None
    next: str | None = None
    only_on_fail: bool = False
    phase: Phase | None = None  # custom steps only; built-in handlers have their own
    check: Literal["secrets", "code", "dependencies", "config"] | None = None  # scan stations (ADR-0035)
    provider: Literal["local", "github", "snyk", "agent"] | None = None
    tool: str | None = None  # a specific catalogue tool (ADR-0034)
    fail_on: Literal["critical", "high", "medium", "low", "none"] | None = None
    # custom steps only: capabilities beyond observe (read-repo), inside the phase (ADR-0039 §3)
    uses: list[str] | None = None
    position: int | None = None  # index in the lane; end when omitted


class UpdateStationInput(BaseModel):
    """Only the fields that are sent are changed; send null to clear a route."""

    on_fail: str | None = None
    next: str | None = None
    only_on_fail: bool | None = None
    handler: str | None = None
    agent: str | None = None
    phase: Phase | None = None
    check: Literal["secrets", "code", "dependencies", "config"] | None = None  # scan stations (ADR-0035)
    provider: Literal["local", "github", "snyk", "agent"] | None = None
    tool: str | None = None  # a specific catalogue tool (ADR-0034)
    fail_on: Literal["critical", "high", "medium", "low", "none"] | None = None
    uses: list[str] | None = None  # custom steps only (ADR-0039 §3)


class ReorderStationsInput(BaseModel):
    order: list[str]


class PublishInput(BaseModel):
    note: str = Field(min_length=3, max_length=200)


class CheckView(BaseModel):
    """One readiness check. `failed` blocks what it guards (new products and/or new
    iterations); `degraded` is shown but never blocks."""

    id: str
    title: str
    area: str  # agents | build | registry | scan | deploy | publish | workflow
    state: str  # ready | degraded | failed
    reasons: list[str] = Field(default_factory=list)
    integration: str | None = None
    blocks: list[str] = Field(default_factory=list)  # "product", "change"


class PreflightView(BaseModel):
    blueprint: str
    environment: str
    state: str  # ready | degraded | failed
    checked_at: datetime
    duration_ms: int
    checks: list[CheckView]


class ReadinessView(BaseModel):
    state: str  # ready | degraded | failed | unknown
    reasons: list[str] = Field(default_factory=list)


class IntegrationView(BaseModel):
    id: str
    provider: str
    capabilities: list[str]
    settings: dict[str, Any] = Field(default_factory=dict)  # non-secret options only
    auth: str | None = None  # the secret *reference* or identity; never a value
    readiness: ReadinessView
    used_by: list[str] = Field(default_factory=list)  # environments


class EnvironmentView(BaseModel):
    name: str
    bindings: dict[str, str]  # capability -> integration id
    blueprints: list[str] = Field(default_factory=list)


class DeliveryView(BaseModel):
    integrations: list[IntegrationView]
    environments: list[EnvironmentView]


class DeliveryBinding(BaseModel):
    capability: str
    integration: str
    provider: str


class BlueprintUse(BaseModel):
    """A blueprint whose products run a workflow (ADR-0037: workflows belong to the org)."""

    id: str
    description: str
    target: str  # new | repo
    environment: str = "local"  # where its delivery steps run
    delivery: list[DeliveryBinding] = Field(default_factory=list)


class WorkflowSummary(BaseModel):
    workflow_id: str
    name: str = ""
    # the lane (ADR-0039): what it works on and the change kinds it serves; a factory default
    # serves every product of that kind of work that has no org workflow assigned
    works_on: str = "factory"
    kinds: list[str] = Field(default_factory=list)
    factory_default: bool = False
    blueprints: list[str] = Field(default_factory=list)  # blueprints whose products it can serve
    products: list[str] = Field(default_factory=list)  # product slugs assigned to it (org workflows)
    active_version: int
    description: str
    template: str | None
    stations: int
    agents: int
    draft_dirty: bool


class TemplateInfo(BaseModel):
    name: str
    description: str
    stations: list[str]
    agents: list[str]
    docs: list[str]


class FromTemplateInput(BaseModel):
    template: str


class FromGitHubInput(BaseModel):
    repo: str = Field(description="owner/name or https://github.com/owner/name")
    path: str = Field(default="", description="folder containing workflow.yaml")
    ref: str = Field(default="main", description="branch, tag or commit sha (pinned to a commit on import)")


Product.model_rebuild()


# ----------------------------------------------------------- model routing --
class SecondOpinionInput(BaseModel):
    enabled: bool | None = None
    stations: list[str] | None = None
    models: list[str] | None = None
    mode: Literal["strict", "advisory"] | None = None


class ModelRoutingInput(BaseModel):
    """An admin's change to model routing (ADR-0059). A field left out keeps its current value;
    `reset` drops every runtime change and goes back to the config's `model_routing`."""

    enabled: bool | None = None
    failover: bool | None = None
    max_failovers: int | None = Field(default=None, ge=0, le=5)
    chains: dict[str, list[str]] | None = None
    stations: dict[str, str] | None = None
    second_opinion: SecondOpinionInput | None = None
    reset: bool = False


class ModelRoutingView(BaseModel):
    enabled: bool
    failover: bool
    max_failovers: int
    chains: dict[str, list[str]]  # as set (tier -> models)
    stations: dict[str, str]  # station pins (station id -> tier or model)
    second_opinion: dict[str, Any]
    source: Literal["config", "admin"]  # where these settings come from
    updated_by: str | None = None
    updated_at: str | None = None
    tiers: dict[str, str]  # models.<tier>: what each tier is with routing off
    effective: dict[str, list[str]]  # the chain each tier's calls use now (one model when off)
    pinned: dict[str, list[str]]  # the chain each pinned station's calls use now
    gateway: str  # direct | litellm: non-Claude models need litellm
    editable: bool  # the caller is an admin
    problems: list[str] = Field(default_factory=list)  # why the settings can't run (empty: they can)


# ------------------------------------------------------------------ pricing --
class PriceView(BaseModel):
    model: str
    vendor: str = ""
    input: float | None = None  # USD per million tokens; None: no price known
    output: float | None = None
    cache_read: float | None = None
    cache_write: float | None = None
    source: str = ""  # config | gateway | shipped; empty: unpriced
    as_of: str = ""
    priced: bool = True


class CostRow(BaseModel):
    station: str
    model: str
    role: str  # primary | second opinion
    vendor: str = ""
    tokens: dict[str, int]
    usd: float | None = None  # None: the model has no price


class CostEstimateView(BaseModel):
    """What a new product costs with these models (ADR-0060): the tokens this factory's recent new
    products used, station by station, priced on the models the routing gives each station."""

    mode: str
    deliveries: int = 0
    usd: float | None = None  # per new product with this routing; None: nothing to estimate from
    recorded_usd: float | None = None  # what those products cost as recorded, for comparison
    complete: bool = True  # every model in play has a price
    unpriced: list[str] = Field(default_factory=list)
    stations: list[CostRow] = Field(default_factory=list)
    prices: list[PriceView] = Field(default_factory=list)  # every model the routing can use
    text: str
