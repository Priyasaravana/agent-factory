"""`agent-factory` CLI: serve the API, export the OpenAPI contract, manage workflows."""

from __future__ import annotations

import argparse
import json
import os
import pwd
import shutil
import sys
from pathlib import Path

RUNTIME_USER = "factory"


def drop_root(user: str = RUNTIME_USER) -> list[str] | None:
    """`docker compose exec factory agent-factory …` runs as root: the image starts
    as root so its entrypoint can fix ownership, and only the main process drops to
    `factory`. Anything the CLI then writes under /data (worktrees, exports, the
    sandbox probe dir) would be root-owned and unwritable for the server and the
    sandbox (uid 10001). Re-exec as the runtime user. Returns the argv it would
    exec (None when nothing to do); outside the image there is no such user."""
    if os.geteuid() != 0 or os.environ.get("AGENT_FACTORY_ALLOW_ROOT") == "1":
        return None
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return None
    setpriv = shutil.which("setpriv")
    if not setpriv:
        return None
    return [setpriv, f"--reuid={pw.pw_uid}", f"--regid={pw.pw_gid}", "--init-groups", sys.argv[0], *sys.argv[1:]]


def run() -> None:
    """Console-script entry point: drop root first, then run the CLI. (main() stays
    side-effect free so tests and callers can use it in-process.)"""
    argv = drop_root()
    if argv:
        pw = pwd.getpwnam(RUNTIME_USER)
        env = {**os.environ, "HOME": pw.pw_dir, "USER": RUNTIME_USER, "LOGNAME": RUNTIME_USER}
        os.execve(argv[0], argv, env)  # noqa: S606 - fixed argv: setpriv + our own argv
    main()


def main() -> None:
    parser = argparse.ArgumentParser(prog="agent-factory")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the API + engine")
    serve.add_argument("--host", default="0.0.0.0")  # noqa: S104 - container-internal
    serve.add_argument("--port", type=int, default=8000)
    exp = sub.add_parser("openapi", help="write the OpenAPI contract for the web UI")
    exp.add_argument("--out", default="../web/openapi.json")

    wf = sub.add_parser("workflow", help="versioned workflow management (one workflow per blueprint)")
    wf.add_argument("--id", default=None, help="workflow (= blueprint) id; default: the first blueprint")
    wsub = wf.add_subparsers(dest="wf_cmd", required=True)
    wsub.add_parser("list", help="list workflows")
    wsub.add_parser("templates", help="list built-in workflow templates")
    wsub.add_parser("versions", help="list versions of a workflow")
    we = wsub.add_parser("export", help="write a version as workflow.yaml + agents/*.md + docs/*.md")
    we.add_argument("--out", required=True)
    we.add_argument("--version", type=int, default=None, help="default: the active version")
    wi = wsub.add_parser("import", help="validate a workflow folder and store it as a new version")
    wi.add_argument("path")
    wi.add_argument("--note", required=True, help="what changed, e.g. 'add security-review after build'")
    wi.add_argument("--no-activate", action="store_true", help="store without making it active")
    wa = wsub.add_parser("activate", help="make a version active for new changes (rollback)")
    wa.add_argument("version", type=int)

    sk = sub.add_parser("skills", help="skills library")
    ssub = sk.add_subparsers(dest="sk_cmd", required=True)
    sc = ssub.add_parser("cache", help="fetch the config's default_skills at their pinned commits (image build)")
    sc.add_argument("--out", required=True)

    rs = sub.add_parser(
        "reset", help="fresh start (ADR-0037): drop products, changes and workflows; keep members, skills, config"
    )
    rs.add_argument("--confirm", action="store_true", help="really delete (without it: show what would go)")
    ap = sub.add_parser("apps", help="the products, where each lives, and its first admin's sign-in")
    ap.add_argument("slug", nargs="?", help="one app (as `apps` lists it): its address and admin")
    ap.add_argument("--password", action="store_true", help="also show the admin's password")
    ap.add_argument("--password-only", action="store_true", help="print only the password (for a clipboard)")
    fd = sub.add_parser(
        "factory-drill",
        help="record this install's factory restore drill (incident response runs automatically only once one passed)",
    )
    fd.add_argument("result", choices=["passed", "failed", "show"])
    fd.add_argument("--rto-minutes", type=float, default=None, help="site-loss drill: minutes to a running factory")
    fd.add_argument("--rpo-minutes", type=float, default=None, help="site-loss drill: minutes of data lost")
    fd.add_argument("--by", default="", help="who ran the drill")
    fd.add_argument(
        "--note", default="", help="where it was restored to and what was verified (at least 20 characters)"
    )
    mi = sub.add_parser(
        "mirror",
        help="the healthy-release mirror (issue #236): verify a checkout, or promote this factory from it after a "
        "site loss",
    )
    mi.add_argument("action", choices=["verify", "promote"])
    mi.add_argument("folder", help="a checkout of the mirror repository")
    mi.add_argument("--fingerprint", required=True, help="the old factory's evidence key fingerprint (SHA256:…)")
    mi.add_argument("--confirm", action="store_true", help="promote: yes, take the mirror's newer records")
    sub.add_parser("continuity", help="single-instance warning and recovery status (backups, mirror, drill)")
    bl = sub.add_parser(
        "baselines",
        help="the G0 baselines from this install's store, as docs/outcomes.md's section (make baselines)",
    )
    bl.add_argument("--days", type=int, default=365, help="the window (default: a year, so every live run so far)")
    bl.add_argument("--install", default="", help="where it was taken, e.g. 'reference install (Mac)'")
    bl.add_argument("--version", default="", help="the factory's commit (make baselines passes git's)")
    bl.add_argument("--into", default="", help="'-': read docs/outcomes.md on stdin, write it back on stdout")
    ek = sub.add_parser(
        "evidence-key",
        help="the key that signs sealed evidence (ADR-0050): show it to publish, or rotate it",
    )
    ek.add_argument("action", choices=["show", "rotate"])
    ek.add_argument("--confirm", action="store_true", help="rotate: yes, make a new key (the old one stays trusted)")
    ky = sub.add_parser(
        "keys",
        help="the keys that encrypt data at rest (ADR-0058): status, rotate, a recovery key, recover",
    )
    ky.add_argument("action", choices=["status", "rotate", "recovery-init", "recover"])
    ky.add_argument("--confirm", action="store_true", help="rotate: yes, add a new key version")
    ky.add_argument("--out", default="", help="recovery-init: write the private recovery key to this new file (0600)")
    ky.add_argument("--key-file", default="", help="recover: the private recovery key")
    ed = sub.add_parser("edition", help="core or enterprise, the licence and the extensions it loads (ADR-0051)")
    ed.add_argument("--require", choices=["core", "enterprise"], help="exit 1 unless this edition is running")
    cf = sub.add_parser("config", help="the factory config and this install's local override")
    cfsub = cf.add_subparsers(dest="cf_cmd", required=True)
    cs = cfsub.add_parser(
        "split-local",
        help="move an install's edits out of the tracked config.yaml into config.local.yaml (once)",
    )
    cs.add_argument("--base", type=Path, required=True, help="the tracked default (e.g. git show HEAD:…)")
    cs.add_argument("--mine", type=Path, required=True, help="the edited config.yaml")
    cs.add_argument("--out", type=Path, required=True, help="where to write the override")
    cs.add_argument("--force", action="store_true", help="replace an existing override")
    sb = sub.add_parser("sandbox", help="agent sandbox (ADR-0014)")
    sbsub = sb.add_subparsers(dest="sb_cmd", required=True)
    sbsub.add_parser("check", help="prepare the sandbox and prove its isolation from inside a real one")
    sctx = sbsub.add_parser(
        "context",
        help="assemble the sandbox image build context and its `build-args` file (CI builds and tests it)",
    )
    sctx.add_argument("--out", required=True)

    args = parser.parse_args()

    if args.cmd == "serve":
        import uvicorn

        from agent_factory.telemetry import logs

        # every line on the log contract (telemetry plan §1); uvicorn's own config would replace it
        logs.configure(os.environ.get("LOG_LEVEL", "INFO"))
        uvicorn.run("agent_factory.app_factory:app", host=args.host, port=args.port, log_config=None)
    elif args.cmd == "openapi":
        from agent_factory.app_factory import create_app

        spec = create_app().openapi()
        Path(args.out).write_text(json.dumps(spec, indent=2) + "\n")
        print(f"wrote {args.out}")
    elif args.cmd == "workflow":
        _workflow(args)
    elif args.cmd == "reset":
        _reset(args.confirm)
    elif args.cmd == "apps":
        _apps(args.slug, args.password, args.password_only)
    elif args.cmd == "skills":
        _skills_cache(Path(args.out))
    elif args.cmd == "baselines":
        _baselines(args.days, args.install, args.version, args.into)
    elif args.cmd == "factory-drill":
        _factory_drill(args.result, args.by, args.note, args.rto_minutes, args.rpo_minutes)
    elif args.cmd == "mirror":
        _mirror(args.action, args.folder, args.fingerprint, args.confirm)
    elif args.cmd == "continuity":
        _continuity()
    elif args.cmd == "evidence-key":
        _evidence_key(args.action, args.confirm)
    elif args.cmd == "keys":
        _keys(args.action, args.confirm, args.out, args.key_file)
    elif args.cmd == "edition":
        _edition(args.require)
    elif args.cmd == "config":
        _config_split(args.base, args.mine, args.out, args.force)
    elif args.cmd == "sandbox" and args.sb_cmd == "context":
        _sandbox_context(Path(args.out))
    elif args.cmd == "sandbox":
        _sandbox_check()


def _baselines(days: int, install: str, version: str, into: str) -> None:
    """Print the baselines section (vision G0), or, with --into -, docs/outcomes.md with it replaced."""
    from datetime import UTC, datetime

    from agent_factory import baselines
    from agent_factory.config import load_factory_config
    from agent_factory.outcomes import outcomes
    from agent_factory.settings import Settings
    from agent_factory.state import SqliteStateStore

    s = Settings()
    data_dir = Path(s.data_dir or load_factory_config(s).factory.data_dir)
    store = SqliteStateStore(data_dir / "factory.db")
    view = outcomes(store, days=days)
    now = datetime.now(UTC)
    text = baselines.section(view, install=install or "this install", version=version or "unknown", taken=now)
    baselines.record(store, view, now)  # what Insights compares against (UI-30)
    sys.stdout.write(baselines.write_into(sys.stdin.read(), text) if into == "-" else text)


def _factory_drill(
    result: str, by: str, note: str, rto_minutes: float | None = None, rpo_minutes: float | None = None
) -> None:
    """Record the factory restore drill (stations-and-teams plan, "Factory continuity"): the factory restored
    to a separate host or folder, its evidence manifests verified and its records matched with the live
    releases. `operate.respond: auto` takes effect only once one has passed; re-run it after an upgrade that
    changes the data format."""
    from datetime import UTC, datetime

    from agent_factory.config import load_factory_config
    from agent_factory.engine.operations import DRILL_PASSED
    from agent_factory.settings import Settings
    from agent_factory.state import SqliteStateStore

    s = Settings()
    data_dir = Path(s.data_dir or load_factory_config(s).factory.data_dir)
    store = SqliteStateStore(data_dir / "factory.db")
    if result == "show":
        print(store.get_meta(DRILL_PASSED) or "no factory restore drill recorded: incident response runs in ask mode")
        return
    if not by.strip() or len(note.strip()) < 20:  # noqa: PLR2004 - a note a reader can check
        sys.exit("say who ran it (--by) and what was restored and verified (--note, at least 20 characters)")
    entry: dict[str, object] = {
        "passed": result == "passed",
        "at": datetime.now(UTC).isoformat(),
        "by": by.strip(),
        "note": note.strip(),
    }
    if rto_minutes is not None or rpo_minutes is not None:  # a site-loss drill (issue #236) measures both
        entry.update(rto_minutes=rto_minutes, rpo_minutes=rpo_minutes)
    store.set_meta(DRILL_PASSED, json.dumps(entry))
    print(json.dumps(entry))


def _store() -> tuple[Path, object]:
    from agent_factory.config import load_factory_config
    from agent_factory.settings import Settings
    from agent_factory.state import SqliteStateStore

    s = Settings()
    data_dir = Path(s.data_dir or load_factory_config(s).factory.data_dir)
    return data_dir, SqliteStateStore(data_dir / "factory.db")


def _mirror(action: str, folder: str, fingerprint: str, confirm: bool) -> None:
    """Verify a mirror checkout against a fingerprint given out of band, or promote this (restored or new) factory
    from it: a product whose mirror record is newer than its own takes the mirror's healthy release, and incident
    response asks before acting on it until a reading matches it with the live one."""
    from agent_factory import continuity
    from agent_factory.engine.operations import RECONCILE
    from agent_factory.telemetry import FACTORY_ID_META

    docs, refused = continuity.read_mirror(folder, fingerprint)
    for r in refused:
        print(f"refused  {r}")
    if action == "verify" or not docs:
        print(f"{len(docs)} record(s) verify" + ("" if docs else "; nothing to promote"))
        sys.exit(1 if refused or not docs else 0)
    if refused:
        sys.exit(1)
    _, store = _store()
    own = store.get_meta(FACTORY_ID_META)  # type: ignore[attr-defined]
    if any(doc["factory_id"] != own for doc in docs):
        sys.exit("refused: the mirror belongs to a different factory; restore its backup first")
    by_id = {p.id: p for p in store.list_products()}  # type: ignore[attr-defined]
    changed: list[str] = []
    for doc in docs:
        slug = doc["product"]["slug"]
        if doc.get("retired"):
            print(f"skip     {slug}: the mirror records this product as retired")
            continue
        p = by_id.get(doc["product"]["id"])
        if p is None or p.slug != slug:
            print(f"skip     {slug}: no matching product in this factory (restore its backup first)")
            continue
        if p.retirement is not None or p.archived_at:
            print(f"skip     {slug}: the product is archived or retired in this factory")
            continue
        rel = continuity.as_release(doc)
        if p.release is not None and (p.release.restored_at or p.release.at) >= (rel.restored_at or rel.at):
            print(f"keep     {slug}: this factory's record is as new (iteration {p.release.iteration})")
            continue
        print(f"{'take' if confirm else 'would take'}  {slug}: iteration {rel.iteration}, revision {rel.revision}")
        if confirm:
            p.release = rel
            store.save_product(p)  # type: ignore[attr-defined]
            changed.append(p.id)
    if confirm and changed:
        pending = set(json.loads(store.get_meta(RECONCILE) or "[]")) | set(changed)  # type: ignore[attr-defined]
        store.set_meta(RECONCILE, json.dumps(sorted(pending)))  # type: ignore[attr-defined]
    if not confirm:
        print("dry run: add --confirm to take them")


def _continuity() -> None:
    """The single-instance warning and what keeps this install recoverable (issue #236)."""
    from agent_factory import continuity
    from agent_factory.config import load_factory_config
    from agent_factory.engine.operations import DRILL_PASSED
    from agent_factory.settings import Settings

    data_dir, store = _store()
    cfg = load_factory_config(Settings())
    print("WARNING: " + continuity.WARNING)
    backups = sorted(Path("backups").glob("agent-factory-*")) if Path("backups").is_dir() else []
    print(f"backups here: {len(backups)}" + (f", newest {backups[-1].name}" if backups else " (run make backup)"))
    print(f"release mirror: {cfg.continuity.mirror.repo or 'not configured (continuity.mirror.repo)'}")
    print(f"factory restore drill: {store.get_meta(DRILL_PASSED) or 'never recorded'}")  # type: ignore[attr-defined]


def _evidence_key(action: str, confirm: bool) -> None:
    """Show the evidence signing key (publish its fingerprint where people who check bundles will find it),
    or rotate it: the old public key is kept as trusted, so evidence sealed before still verifies here;
    bundles already handed out verify against the old fingerprint."""
    from agent_factory import signing
    from agent_factory.config import load_factory_config
    from agent_factory.settings import Settings

    s = Settings()
    data_dir = Path(s.data_dir or load_factory_config(s).factory.data_dir)
    try:
        signer = signing.signer_for(data_dir)  # the local key, or the named one (a customer KMS, ADR-0054)
    except signing.SignerUnavailable as exc:
        sys.exit(str(exc))
    if action == "rotate":
        if not isinstance(signer, signing.LocalSigner):
            sys.exit(
                f"the evidence key is held in {getattr(signer, 'kind', 'an extension')}: rotate it there (a new key "
                "version), put the old fingerprint in AGENT_FACTORY_KMS_ALSO_TRUST and point AGENT_FACTORY_KMS_KEY "
                "at the new one (ADR-0054)"
            )
        if not confirm:
            sys.exit("rotating makes a new signing key; publish its fingerprint again. Re-run with --confirm.")
        old, new = signer.rotate()
        print(json.dumps({"retired": old, "fingerprint": new}))
        return
    try:
        blob = signer.public_blob()
    except Exception as exc:  # noqa: BLE001 — a KMS that can't be reached: say so, no traceback
        sys.exit(f"the evidence key can't be read: {exc}")
    print(f"held in:         {getattr(signer, 'kind', 'extension')} ({getattr(signer, 'key_ref', '')})")
    print(f"fingerprint:     {signing.fingerprint(blob)}")
    print(f"public key:      {signing.public_line(blob)}")
    print(f"allowed_signers: {signing.allowed_signers_line(blob)}")
    others = signer.retired() if isinstance(signer, signing.LocalSigner) else sorted(signer.trusted() - {blob})
    for fp in (signing.fingerprint(b) for b in others):
        print(f"retired, still trusted: {fp}")


def _keys(action: str, confirm: bool, out: str, key_file: str) -> None:
    """The keys that encrypt data at rest (ADR-0058). `recovery-init` makes the offline recovery key pair: the
    private half goes to a new file for its holders (move it off this host), the public half is printed for
    AGENT_FACTORY_RECOVERY_PUBLIC_KEY. `recover` writes back escrowed KEK versions that are missing."""
    import os

    from agent_factory import envelope, recovery, telemetry
    from agent_factory.config import load_factory_config
    from agent_factory.settings import Settings
    from agent_factory.state import SqliteStateStore

    if action == "recovery-init":
        if not out:
            sys.exit("recovery-init needs --out FILE for the private key (a new file; move it offline after)")
        key = recovery.RecoveryKey.generate()
        try:
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            sys.exit(f"{out} exists: never overwrite a recovery key")
        with os.fdopen(fd, "w") as fh:
            fh.write(key.text() + "\n")
        print(key.public().text())
        return
    s = Settings()
    data_dir = Path(s.data_dir or load_factory_config(s).factory.data_dir)
    factory = telemetry.factory_id(SqliteStateStore(data_dir / "factory.db"))
    try:
        keyring = envelope.keyring_for(data_dir, factory)
    except (envelope.EnvelopeError, OSError) as exc:
        sys.exit(f"the keyring can't be set up: {exc}")
    if not isinstance(keyring, envelope.LocalKeyring):
        sys.exit(f"keys are held in {keyring.kind}: rotate and recover them there (ADR-0058)")
    if action == "rotate":
        if not confirm:
            sys.exit("rotating adds a new key version (old ones stay until re-wrapped). Re-run with --confirm.")
        old, new = keyring.rotate()
        print(json.dumps({"previous": old, "current": new}))
    elif action == "recover":
        if not key_file:
            sys.exit("recover needs --key-file with the private recovery key")
        try:
            restored = recovery.restore(keyring.dir, factory, recovery.RecoveryKey.parse(Path(key_file).read_text()))
        except (envelope.EnvelopeError, OSError, ValueError) as exc:
            sys.exit(f"recovery failed: {exc}")
        print(json.dumps({"restored": restored}))
    else:
        versions = keyring.versions()
        escrowed = sorted(int(p.stem[1:]) for p in keyring.dir.glob("v*.recovery") if p.stem[1:].isdigit())
        print(
            json.dumps(
                {
                    "factory": factory,
                    "keyring": "local",
                    "current": f"local:{versions[-1]}" if versions else None,
                    "versions": versions,
                    "escrowed": escrowed,
                    "recovery_key_set": bool(os.environ.get(recovery.PUBLIC_ENV)),
                }
            )
        )


def _edition(require: str | None) -> None:
    """Load the installed extensions exactly as the factory does at start and print what came of them
    (no key material). `--require` makes it a check: the release job proves each image's edition."""
    from agent_factory import extensions

    reg = extensions.load()
    out = {
        "edition": reg.edition,
        "licence": reg.licence,
        "extensions": [vars(e) for e in reg.loaded],
    }
    print(json.dumps(out, indent=2, default=str))
    if require and reg.edition != require:
        sys.exit(f"expected the {require} edition, found {reg.edition}")


def _config_split(base: Path, mine: Path, out: Path, force: bool) -> None:
    """Write the override that turns the tracked default into this install's edited config, then prove
    it: the default plus the override must load to exactly the edited config. Nothing is changed in
    config.yaml; restoring it (`git checkout`) is left to the person, after they read the override."""
    import yaml

    from agent_factory.config import diff, load_config

    if out.exists() and not force:
        sys.exit(f"{out} exists: merge by hand, or re-run with --force to replace it")
    over, dropped = diff(yaml.safe_load(base.read_text()) or {}, yaml.safe_load(mine.read_text()) or {})
    if dropped:
        sys.exit(
            "your config removes settings the default has, which an override can't do: "
            + ", ".join(dropped)
            + ". Set them to the value you want instead (or null), then run this again."
        )
    header = (
        "# This install's own settings, merged over config.yaml (gitignored: never commit it).\n"
        "# Mappings merge key by key; a list or a value replaces the default's. Made by\n"
        "# `make config-split` from your edits; see config.local.example.yaml.\n"
    )
    out.write_text(header + (yaml.safe_dump(over, sort_keys=False, allow_unicode=True) if over else "{}\n"))
    if load_config(base, out).model_dump() != load_config(mine).model_dump():
        out.unlink()
        sys.exit("the split would change your settings; nothing was written. Please report this.")
    keys = load_config(base, out).local_overrides
    print(f"wrote {out}: {len(keys)} setting(s): {', '.join(keys) or '(none)'}")
    print("the default plus this override loads exactly as your edited config.yaml.")
    print("next: read it, then `git checkout -- .agent-factory/config.yaml` and `make upgrade`.")


def _apps(slug: str | None, password: bool, password_only: bool) -> None:
    import sys

    from agent_factory import apps
    from agent_factory.config import load_factory_config
    from agent_factory.settings import Settings
    from agent_factory.state import SqliteStateStore

    s = Settings()
    data_dir = Path(s.data_dir or load_factory_config(s).factory.data_dir)
    products = [p for p in SqliteStateStore(data_dir / "factory.db").list_products() if not p.eval_run_id]
    if not slug:
        live = [p for p in products if not p.archived_at]
        found = {p.id: apps.admin_from_secret(apps.kubectl_secret(p) or "") for p in live}
        print(apps.table([apps.row(p, found.get(p.id)) for p in sorted(products, key=lambda p: p.slug)]))
        return
    product = next((p for p in products if p.slug == slug), None)
    if product is None:
        sys.exit(f"no app '{slug}': `agent-factory apps` lists them")
    admin = None if product.archived_at else apps.admin_from_secret(apps.kubectl_secret(product) or "")
    if password_only:
        if admin is None:
            sys.exit(f"no admin account for '{slug}' in the cluster")
        print(admin.password)
        return
    print(apps.detail(product, admin, show_password=password))


def _reset(confirm: bool) -> None:
    from agent_factory import reset
    from agent_factory.config import load_factory_config
    from agent_factory.settings import Settings
    from agent_factory.state import SqliteStateStore

    s = Settings()
    data_dir = Path(s.data_dir or load_factory_config(s).factory.data_dir)
    store = SqliteStateStore(data_dir / "factory.db")
    what = reset.plan(store, data_dir) if not confirm else reset.reset(store, data_dir)
    for name, n in what.items():
        print(f"  {n:>6}  {name}")
    if confirm:
        print("reset: the next start seeds the standard workflow")
    else:
        print("nothing deleted: run again with --confirm to delete the above")


def _sandbox_context(out: Path) -> None:
    """The build context the engine builds the sandbox from, plus `<out>/build-args`: the
    `docker build` arguments for the layers the installed packs ask for (ADR-0041 §4), so CI
    builds and tests the same image the engine would."""
    from agent_factory.app_factory import sandbox_layers
    from agent_factory.config import load_config
    from agent_factory.packs import install
    from agent_factory.sandbox import toolchain
    from agent_factory.sandbox.manager import assemble_context
    from agent_factory.settings import Settings

    s = Settings()
    home = Path(s.factory_home)
    problem = assemble_context(home, out)
    if problem:
        raise SystemExit(problem)
    config = Path(s.factory_config)
    cfg = load_config(config if config.is_file() else home / ".agent-factory" / "config.yaml", s.factory_config_local)
    args = toolchain.build_args(sandbox_layers(install(cfg, home)), toolchain.from_home(home))
    (out / "build-args").write_text(" ".join(args) + "\n")
    print(f"sandbox build context in {out}; build args: {' '.join(args) or '(none)'}")


def _sandbox_check() -> None:
    import asyncio
    import sys

    from agent_factory.app_factory import effective_sandbox, sandbox_layers
    from agent_factory.config import load_factory_config
    from agent_factory.packs import install
    from agent_factory.sandbox import SandboxManager
    from agent_factory.settings import Settings

    s = Settings()
    cfg = load_factory_config(s)
    # the same egress as the engine's (gateway included), or ensure() would rebuild the proxy without it
    sb = effective_sandbox(cfg)
    # and the same image layers, or the check would build (and test) a different image
    layers = sandbox_layers(install(cfg, Path(s.factory_home)))
    mgr = SandboxManager(sb, Path(s.factory_home), Path(s.data_dir or cfg.factory.data_dir), layers=layers)
    print(f"sandbox image {mgr.image}; network {sb.network}; egress {sb.egress}; model via {sb.model_endpoint}")
    results = asyncio.run(mgr.probe())
    for r in results:
        print(f"  {'PASS' if r['ok'] else 'FAIL'}  {r['check']}" + (f"  ({r['detail']})" if r.get("detail") else ""))
    failed = [r for r in results if not r["ok"]]
    print(f"{len(results) - len(failed)}/{len(results)} checks passed")
    sys.exit(1 if failed else 0)


def _skills_cache(out: Path) -> None:
    """Copy each default skill folder to <out>/<repo>/<sha>/<path>, so a new
    factory can install them without GitHub access."""
    import shutil

    from agent_factory.config import load_factory_config
    from agent_factory.github import fetch_dir
    from agent_factory.secret_refs import SecretResolver
    from agent_factory.settings import Settings
    from agent_factory.skills import seed_dir

    settings = Settings()
    cfg = load_factory_config(settings)
    for src in cfg.default_skills:
        for path in src.paths:
            dest = seed_dir(out, src.repo, src.sha, path)
            if (dest / "SKILL.md").exists():
                continue
            fetched = fetch_dir(
                src.repo, path, src.sha, SecretResolver(settings).resolve_optional(cfg.skills_github_token_ref)
            )
            try:
                shutil.copytree(fetched.root, dest, ignore=shutil.ignore_patterns(".git"))
            finally:
                fetched.cleanup()
            print(f"cached {src.repo}/{path}@{src.sha[:7]}")
        if src.license:
            notice = out / src.repo / src.sha / "NOTICE"
            notice.write_text(
                f"Skills from https://github.com/{src.repo} at {src.sha}, {src.license} licensed.\n"
                f"License: https://github.com/{src.repo}/blob/{src.sha}/LICENSE\n"
            )


def _workflow(args: argparse.Namespace) -> None:
    from agent_factory.app_factory import build_factory
    from agent_factory.engine.workflows import WorkflowError
    from agent_factory.workflow import export_workflow_dir

    registry = build_factory().workflows
    try:
        if args.wf_cmd == "list":
            for w in registry:
                print(f"{w.workflow_id:<24} v{w.active_version():<4} {w.get().description}")
            return
        if args.wf_cmd == "templates":
            for name, doc in registry.templates():
                print(f"{name:<28} {len(doc.stations)} stations  {doc.description}")
            return
        w = registry[args.id or registry.ids()[0]]
        if args.wf_cmd == "versions":
            for v in w.versions():
                mark = "*" if v.active else " "
                print(f"{mark} v{v.version:<4} {v.created_at[:19]}  {v.stations} stations, {v.agents} agents  {v.note}")
        elif args.wf_cmd == "export":
            version = args.version or w.active_version()
            export_workflow_dir(w.get(version), Path(args.out))
            print(f"exported {w.workflow_id} v{version} to {args.out}")
        elif args.wf_cmd == "import":
            version = w.import_dir(Path(args.path), args.note, activate=not args.no_activate)
            print(f"stored {w.workflow_id} v{version}" + ("" if args.no_activate else " (active)"))
        elif args.wf_cmd == "activate":
            w.activate(args.version)
            print(f"{w.workflow_id} v{args.version} is now active for new changes")
    except WorkflowError as exc:
        raise SystemExit(f"error: {exc}") from exc


if __name__ == "__main__":
    run()
