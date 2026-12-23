"""`app seed` and `app users ...` commands."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

BUSINESSES = [("PURE Education", "pure-education"), ("Anime House", "anime-house"), ("GPM", "gpm")]


def _run(coro_fn, *args):  # type: ignore[no-untyped-def]
    from app.config import alchemy

    async def runner() -> None:
        async with alchemy.get_session() as session:
            await coro_fn(session, *args)
            await session.commit()
        await alchemy.get_engine().dispose()

    asyncio.run(runner())


async def _seed(session: AsyncSession, admin_email: str | None, admin_password: str | None, admin_name: str) -> None:
    from sqlalchemy import select

    from app.db import models as m
    from app.domain.organization.setup import setup_company
    from app.lib import crypt

    if admin_email:
        existing = (await session.execute(select(m.User).where(m.User.email == admin_email))).scalar_one_or_none()
        if existing is not None:
            click.echo(f"Admin {admin_email} already exists, left unchanged")
        elif not admin_password:
            msg = "--admin-password is required when creating the admin user"
            raise click.UsageError(msg)
        else:
            session.add(
                m.User(
                    email=admin_email,
                    name=admin_name,
                    hashed_password=await crypt.get_password_hash(admin_password),
                    is_superuser=True,
                )
            )
            await session.flush()
            click.echo(f"Created admin {admin_email}")

    group = (await session.execute(select(m.Company).limit(1))).scalar_one_or_none()
    if group is None:
        group = m.Company(name="PURE ERP")
        session.add(group)
        await session.flush()

    for name, slug in BUSINESSES:
        business = (await session.execute(select(m.Business).where(m.Business.slug == slug))).scalar_one_or_none()
        if business is None:
            business = m.Business(company_id=group.id, name=name, slug=slug)
            session.add(business)
            await session.flush()
            click.echo(f"Created company {name}")
        # Roles, pipeline and security settings, with every super admin as a member.
        await setup_company(session, business)


@click.command(
    name="seed", help="Create the companies with their default roles and pipeline, and (optionally) a super admin."
)
@click.option("--admin-email", envvar="SEED_ADMIN_EMAIL", default=None, help="Admin email. Env: SEED_ADMIN_EMAIL")
@click.option(
    "--admin-password", envvar="SEED_ADMIN_PASSWORD", default=None, help="Admin password. Env: SEED_ADMIN_PASSWORD"
)
@click.option("--admin-name", envvar="SEED_ADMIN_NAME", default="Administrator", show_default=True)
def seed_command(admin_email: str | None, admin_password: str | None, admin_name: str) -> None:
    _run(_seed, admin_email, admin_password, admin_name)
    click.echo("Seed complete")


@click.group(name="users", invoke_without_command=False, help="Manage application users.")
def users_group() -> None: ...


async def _create_user(
    session: AsyncSession, email: str, name: str, password: str, role_name: str, business_slugs: tuple[str, ...]
) -> None:
    from sqlalchemy import select

    from app.db import models as m
    from app.domain.organization.setup import ROLES
    from app.lib import crypt

    businesses = list((await session.execute(select(m.Business).where(m.Business.slug.in_(business_slugs)))).scalars())
    if missing := set(business_slugs) - {b.slug for b in businesses}:
        msg = f"Unknown company slug(s): {', '.join(sorted(missing))}"
        raise click.UsageError(msg)
    user = m.User(email=email, name=name, hashed_password=await crypt.get_password_hash(password))
    for business in businesses:
        role = await session.scalar(select(m.Role).where(m.Role.business_id == business.id, m.Role.name == role_name))
        if role is None:
            msg = f"{business.name} has no role '{role_name}'. Run `app seed` first or pick one of: {', '.join(ROLES)}"
            raise click.UsageError(msg)
        user.memberships.append(m.Membership(business_id=business.id, role_id=role.id))
    session.add(user)
    click.echo(f"Created {email} as {role_name} in {', '.join(b.name for b in businesses) or 'no company'}")


@users_group.command(name="create", help="Create a user with a role in one or more companies.")
@click.option("--email", required=True)
@click.option("--name", required=True)
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
@click.option("--role", "role_name", default="Marketing", show_default=True)
@click.option(
    "--business",
    "business_slugs",
    multiple=True,
    help="Company slug, repeatable: pure-education, anime-house, gpm",
)
def create_user(email: str, name: str, password: str, role_name: str, business_slugs: tuple[str, ...]) -> None:
    _run(_create_user, email, name, password, role_name, business_slugs)


@click.group(name="storage", invoke_without_command=False, help="Manage the file store.")
def storage_group() -> None: ...


def _garage_init(admin_url: str, token: str, access_key: str, secret_key: str, bucket: str, capacity_gb: int) -> None:
    """Make a fresh Garage node usable: give it storage, import the API's key, create the bucket. Safe to rerun."""
    import logging
    import time

    import httpx

    logging.getLogger("httpx").setLevel(logging.WARNING)
    client = httpx.Client(base_url=admin_url.rstrip("/"), headers={"Authorization": f"Bearer {token}"}, timeout=10)
    for attempt in range(30):  # the container may still be starting
        try:
            status = client.get("/v2/GetClusterStatus").raise_for_status().json()
            break
        except httpx.HTTPError:
            if attempt == 29:
                raise
            time.sleep(1)

    layout = client.get("/v2/GetClusterLayout").raise_for_status().json()
    if not layout["roles"]:
        node = status["nodes"][0]["id"]
        client.post(
            "/v2/UpdateClusterLayout",
            json={"roles": [{"id": node, "zone": "dc1", "capacity": capacity_gb * 1_000_000_000, "tags": []}]},
        ).raise_for_status()
        client.post("/v2/ApplyClusterLayout", json={"version": layout["version"] + 1}).raise_for_status()
        click.echo(f"Storage: gave this node {capacity_gb} GB")

    key = client.get("/v2/GetKeyInfo", params={"id": access_key})
    if key.status_code == 404:
        client.post(
            "/v2/ImportKey", json={"accessKeyId": access_key, "secretAccessKey": secret_key, "name": "pure-erp-api"}
        ).raise_for_status()
        click.echo("Storage: imported the API key")
    else:
        key.raise_for_status()

    found = client.get("/v2/GetBucketInfo", params={"globalAlias": bucket})
    if found.status_code == 404:
        found = client.post("/v2/CreateBucket", json={"globalAlias": bucket})
        click.echo(f"Storage: created bucket {bucket}")
    bucket_id = found.raise_for_status().json()["id"]
    client.post(
        "/v2/AllowBucketKey",
        json={
            "bucketId": bucket_id,
            "accessKeyId": access_key,
            "permissions": {"read": True, "write": True, "owner": True},
        },
    ).raise_for_status()
    click.echo(f"Storage: bucket {bucket} is ready")


@storage_group.command(
    name="init", help="Set up the Garage container (key and bucket). Skipped without STORAGE_ADMIN_URL."
)
def storage_init() -> None:
    from app.lib.settings import get_settings

    settings = get_settings().storage
    if settings.BACKEND != "s3" or not settings.ADMIN_URL:
        click.echo("Storage: no STORAGE_ADMIN_URL, nothing to set up (managed buckets are created in their console)")
        return
    if not (settings.ACCESS_KEY and settings.SECRET_KEY and settings.ADMIN_TOKEN):
        msg = "Set STORAGE_ACCESS_KEY, STORAGE_SECRET_KEY and STORAGE_ADMIN_TOKEN"
        raise click.UsageError(msg)
    _garage_init(
        settings.ADMIN_URL,
        settings.ADMIN_TOKEN,
        settings.ACCESS_KEY,
        settings.SECRET_KEY,
        settings.BUCKET,
        settings.CAPACITY_GB,
    )


async def _sweep(session: AsyncSession) -> None:
    from app.domain.files.service import sweep

    result = await sweep(session)
    click.echo(
        f"Storage sweep: {result['unfinished']} unfinished uploads, {result['detached']} files of deleted records, "
        f"{result['objects_deleted']} stored objects removed"
    )


@storage_group.command(name="sweep", help="Remove unfinished uploads and files whose record was deleted.")
def storage_sweep() -> None:
    _run(_sweep)
