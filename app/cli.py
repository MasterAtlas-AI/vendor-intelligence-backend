"""Operational commands. Run `python -m app.cli --help` for the list."""

import asyncio
import contextlib
import getpass
import signal

import typer
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import ValidationFailed
from app.core.logging import configure_logging
from app.core.security import hash_password
from app.db.roles import ensure_app_role, generate_db_password, runtime_database_url
from app.db.session import build_engine, build_sessionmaker, open_session
from app.domain.enums import UserStatus
from app.domain.permissions import PLATFORM_ROLES
from app.domain.principal import TenantContext
from app.modules.auth.service import validate_password_policy
from app.modules.taxonomy.seed import sync_taxonomy
from app.modules.users.models import User
from app.modules.users.rbac import sync_rbac
from app.workers.maintenance import ensure_audit_partitions
from app.workers.runner import JobRunner

cli = typer.Typer(no_args_is_help=True)


@cli.command("create-app-role")
def create_app_role(role: str = typer.Option(None, help="Defaults to APP_DB_ROLE")) -> None:
    """Create the RLS-restricted runtime role (or rotate its password). Uses MIGRATION_DATABASE_URL.

    Prints the DATABASE_URL to put in .env / the service environment.
    """
    settings = get_settings()
    role = role or settings.app_db_role
    password = generate_db_password()
    asyncio.run(ensure_app_role(settings, role, password))
    typer.echo(f"Role {role} is ready. Set this in your environment (shown once):\n")
    typer.echo(f"DATABASE_URL={runtime_database_url(settings, role, password)}")


async def _bootstrap() -> None:
    engine = build_engine(get_settings(), null_pool=True)
    try:
        async with open_session(build_sessionmaker(engine), TenantContext.platform()) as s:
            await sync_rbac(s)
            await sync_taxonomy(s)
            await ensure_audit_partitions(s)
            await s.commit()
    finally:
        await engine.dispose()


@cli.command()
def bootstrap() -> None:
    """Sync permissions/roles and the taxonomy, pre-create audit partitions. Idempotent; run after every migration."""
    asyncio.run(_bootstrap())
    typer.echo("RBAC catalogue and taxonomy synchronised; audit partitions ensured.")


async def _create_platform_user(email: str, name: str, password: str, role: str) -> None:
    engine = build_engine(get_settings(), null_pool=True)
    try:
        async with open_session(build_sessionmaker(engine), TenantContext.platform()) as s:
            user = await s.scalar(select(User).where(User.email == email))
            if user is not None and user.tenant_id is not None:
                raise typer.BadParameter(f"{email} belongs to a tenant; platform users must not")
            if user is None:
                user = User(email=email, full_name=name, tenant_id=None)
                s.add(user)
            user.platform_roles = sorted({*(user.platform_roles or []), role})
            user.password_hash = hash_password(password)
            user.status = UserStatus.ACTIVE
            user.email_verified = True
            await s.commit()
    finally:
        await engine.dispose()


@cli.command("create-platform-user")
def create_platform_user(
    email: str = typer.Option(...),
    name: str = typer.Option(...),
    role: str = typer.Option("super_admin", help=f"One of: {', '.join(PLATFORM_ROLES)}"),
) -> None:
    """Create (or promote) a platform user: super_admin or curator. Prompts for the password."""
    if role not in PLATFORM_ROLES:
        raise typer.BadParameter(f"role must be one of {list(PLATFORM_ROLES)}")
    try:
        # Same validation as the login endpoint, so the account can actually sign in.
        email = TypeAdapter(EmailStr).validate_python(email)
    except ValidationError as exc:
        raise typer.BadParameter(f"invalid email: {exc.errors()[0]['msg']}") from exc
    password = getpass.getpass("Password: ")
    if password != getpass.getpass("Repeat password: "):
        raise typer.BadParameter("Passwords do not match")
    try:
        validate_password_policy(password, email=email, min_length=get_settings().password_min_length)
    except ValidationFailed as exc:
        raise typer.BadParameter("; ".join(e["message"] for e in exc.errors or [])) from exc
    asyncio.run(_create_platform_user(email, name, password, role))
    typer.echo(f"Platform user {email} ready with role {role}.")


@cli.command("export-openapi")
def export_openapi(output: str = typer.Option("openapi.json", help="File to write")) -> None:
    """Write the OpenAPI schema (no database needed). The frontend generates its typed client from it."""
    import json
    from pathlib import Path

    from app.main import create_app

    schema = create_app().openapi()
    Path(output).write_text(json.dumps(schema, indent=2), encoding="utf-8")
    typer.echo(f"Wrote {output} ({len(schema['paths'])} paths)")


async def _run_worker() -> None:
    settings = get_settings()
    engine = build_engine(settings)
    runner = JobRunner(build_sessionmaker(engine), settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # Windows has no add_signal_handler
            loop.add_signal_handler(sig, stop.set)
    await runner.start()
    try:
        await stop.wait()
    finally:
        await runner.stop()
        await engine.dispose()


@cli.command("run-worker")
def run_worker() -> None:
    """Run background jobs in this process (set JOB_RUNNER_ENABLED=false on the API when you use this)."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_run_worker())


async def _extract_attributes() -> tuple[int, int]:
    from sqlalchemy import select

    from app.modules.equipment.extract import extract_spec_attributes
    from app.modules.vendors.models import VendorEquipment

    engine = build_engine(get_settings(), null_pool=True)
    changed = total = 0
    try:
        async with open_session(build_sessionmaker(engine), TenantContext.platform()) as s:
            for row in await s.scalars(select(VendorEquipment)):
                total += 1
                attrs = extract_spec_attributes(row.specs)
                if attrs != (row.attributes or {}):
                    row.attributes = attrs
                    changed += 1
            await s.commit()
    finally:
        await engine.dispose()
    return changed, total


@cli.command("extract-attributes")
def extract_attributes() -> None:
    """Re-read every catalogue product's specs into structured attributes (capacity, head, pressure...)."""
    changed, total = asyncio.run(_extract_attributes())
    typer.echo(f"Structured attributes updated on {changed} of {total} products.")


async def _match_spe_groups(apply: bool, archive_project: str | None, report_path: str) -> str:
    import openpyxl

    from app.modules.equipment.spe_rematch import rematch

    engine = build_engine(get_settings(), null_pool=True)
    try:
        async with open_session(build_sessionmaker(engine), TenantContext.platform()) as s:
            report = await rematch(s, apply=apply, archive_project=archive_project)
    finally:
        await engine.dispose()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Lines"
    ws.append(["Project", "Tag", "Name", "Service", "Current category", "SPE material group (SAP)", "Discipline",
               "Proposed category", "Action"])  # fmt: skip
    for r in sorted(
        report.lines, key=lambda r: ("fix fill refine keep none".split().index(r.action), r.project, r.tag)
    ):
        ws.append(
            [r.project, r.tag, r.name, r.service, r.current, r.group, r.discipline, r.proposed, r.action]
        )
    rep = wb.create_sheet("Repeats")
    rep.append(["Project", "Tag", "Name", "Service", "Times"])
    for row in report.repeats:
        rep.append(list(row))
    summary = wb.create_sheet("Summary", 0)
    c = report.counts
    summary.append(["Mode", "APPLIED" if apply else "DRY RUN (nothing changed)"])
    for k in ("fill", "refine", "fix", "keep", "none"):
        summary.append([k, c[k]])
    summary.append(["repeated line groups", len(report.repeats)])
    if report.archived_project:
        summary.append([f"project archived: {report.archived_project[0]}", report.archived_project[1]])
    wb.save(report_path)
    return ", ".join(f"{k} {c[k]}" for k in ("fill", "refine", "fix", "keep", "none"))


async def _relink_vendors(tenant: str, apply: bool) -> str:
    from app.modules.equipment.relink import relink

    engine = build_engine(get_settings(), null_pool=True)
    try:
        async with open_session(build_sessionmaker(engine), TenantContext.platform()) as s:
            report = await relink(s, tenant, apply=apply)
    finally:
        await engine.dispose()
    out = [f"{'Linked' if apply else 'Would link'} {report.lines} lines ({len(report.links)} names):"]
    out += [f"  {x.lines:4}  {x.role:12} {x.name!r} -> {x.vendor} [{x.how}]" for x in report.links]
    top = sorted(report.unmatched.items(), key=lambda kv: -kv[1])
    out.append(f"No vendor record for {sum(report.unmatched.values())} lines ({len(top)} names), e.g. "
               + ", ".join(f"{n} ({c})" for n, c in top[:15]))  # fmt: skip
    return "\n".join(out)


@cli.command("relink-equipment-vendors")
def relink_equipment_vendors(
    tenant: str = typer.Option("spog", help="Organization slug"),
    apply: bool = typer.Option(False, help="Write the links (default: a dry run that only lists them)"),
) -> None:
    """Link equipment lines to vendor records by the vendor / manufacturer name on them (missing links only)."""
    typer.echo(asyncio.run(_relink_vendors(tenant, apply)))


@cli.command("match-spe-groups")
def match_spe_groups(
    apply: bool = typer.Option(
        False, help="Write the changes (default: a dry run that only writes the report)"
    ),
    archive_project: str = typer.Option(None, help="Also archive this project and its lines, e.g. 'Testing'"),
    report: str = typer.Option("spe_material_groups_report.xlsx", help="Report workbook to write"),
) -> None:
    """Match SPE's equipment lines to SPE's SAP material groups and fix their categories (see spe_rematch)."""
    typer.echo(asyncio.run(_match_spe_groups(apply, archive_project, report)) + f" -> {report}")


async def _load_spe_material_codes(folder: str, apply: bool) -> str:
    from collections import Counter
    from pathlib import Path

    from app.modules.equipment.spe_material_groups import TENANT_SLUG
    from app.modules.materials.service import load_codes
    from app.modules.materials.spe_import import read_spe_codes
    from app.modules.tenants.models import Tenant

    codes, files = read_spe_codes(Path(folder))
    by = Counter(c.discipline for c in codes)
    text = f"{len(codes)} codes from {len(files)} files: " + ", ".join(
        f"{k} {v}" for k, v in by.most_common()
    )
    if not apply:
        return text + " (dry run: nothing written)"
    engine = build_engine(get_settings(), null_pool=True)
    try:
        async with open_session(build_sessionmaker(engine), TenantContext.platform()) as s:
            tenant = await s.scalar(select(Tenant).where(Tenant.slug == TENANT_SLUG))
            if tenant is None:
                raise typer.BadParameter(f"tenant {TENANT_SLUG!r} not found")
            before, after = await load_codes(s, tenant.id, codes, files)
    finally:
        await engine.dispose()
    return text + f" -> loaded for {TENANT_SLUG} (was {before}, now {after})"


@cli.command("load-spe-material-codes")
def load_spe_material_codes(
    folder: str = typer.Argument(
        ..., help="Folder with SPE's code sheets (Material Template - SPOG - *, ...)"
    ),
    apply: bool = typer.Option(False, help="Write them (default: a dry run that only reads the sheets)"),
) -> None:
    """Load SPE's SAP material and service codes from its Excel code sheets (replaces SPE's current codes)."""
    typer.echo(asyncio.run(_load_spe_material_codes(folder, apply)))


if __name__ == "__main__":
    cli()
