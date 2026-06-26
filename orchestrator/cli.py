"""CLI for AI SOC orchestrator management tasks."""

import asyncio
import hashlib
import os
import sys

import click

# ── Encryption helpers (same as MCP server) ────────────────────────────────────

def _get_encryption_key() -> bytes:
    raw = os.environ.get("SOC_DB_ENCRYPTION_KEY", "change-me-32-bytes-minimum-secret")
    return hashlib.sha256(raw.encode()).digest()


def _encrypt(plaintext: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = _get_encryption_key()
    aesgcm = AESGCM(key)
    nonce = os.urandom(12)
    ct = aesgcm.encrypt(nonce, plaintext.encode(), None)
    return (nonce + ct).hex()


# ── DB path helper ─────────────────────────────────────────────────────────────

def _get_db_path() -> str:
    return os.environ.get("SOC_DB_PATH", "/data/soc.db")


# ── Async runner ───────────────────────────────────────────────────────────────

def run_async(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# ── CLI group ─────────────────────────────────────────────────────────────────

@click.group()
def cli():
    """AI SOC Orchestrator CLI."""
    pass


# ── init-db ────────────────────────────────────────────────────────────────────

@cli.command("init-db")
def cmd_init_db():
    """Initialize the SOC database schema."""
    import db as db_module
    db_module.DB_PATH = _get_db_path()
    run_async(db_module.init_db())
    click.echo(f"Database initialized at {_get_db_path()}")


# ── add-section ────────────────────────────────────────────────────────────────

@cli.command("add-section")
@click.option("--id", "section_id", required=True, help="Section ID (e.g. 'networking')")
@click.option("--name", required=True, help="Human-readable section name")
@click.option("--description", default="", help="Optional section description")
def cmd_add_section(section_id: str, name: str, description: str):
    """Add a new section to the SOC database."""
    import aiosqlite

    async def _run():
        async with aiosqlite.connect(_get_db_path()) as db:
            await db.execute(
                "INSERT OR REPLACE INTO sections (id, name, description) VALUES (?, ?, ?)",
                (section_id, name, description),
            )
            await db.commit()

    run_async(_run())
    click.echo(f"Section '{section_id}' ({name}) added.")


# ── add-asset ──────────────────────────────────────────────────────────────────

@cli.command("add-asset")
@click.option("--id", "asset_id", required=True, help="Asset ID")
@click.option("--name", required=True, help="Asset name")
@click.option("--ip", required=True, help="IP address")
@click.option("--type", "asset_type", required=True, help="Asset type (e.g. server, router, workstation)")
@click.option("--section-id", required=True, help="Section ID this asset belongs to")
def cmd_add_asset(asset_id: str, name: str, ip: str, asset_type: str, section_id: str):
    """Add a new asset to the SOC database."""
    import aiosqlite

    async def _run():
        async with aiosqlite.connect(_get_db_path()) as db:
            await db.execute(
                """INSERT OR REPLACE INTO assets (id, name, ip_address, asset_type, section_id)
                   VALUES (?, ?, ?, ?, ?)""",
                (asset_id, name, ip, asset_type, section_id),
            )
            await db.commit()

    run_async(_run())
    click.echo(f"Asset '{asset_id}' ({name}) added to section '{section_id}'.")


# ── list-assets ────────────────────────────────────────────────────────────────

@cli.command("list-assets")
def cmd_list_assets():
    """Print all assets in the SOC database."""
    import aiosqlite

    async def _run():
        async with aiosqlite.connect(_get_db_path()) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, name, ip_address, asset_type, section_id, enabled FROM assets ORDER BY section_id, name"
            ) as cur:
                rows = await cur.fetchall()

        if not rows:
            click.echo("No assets found.")
            return

        click.echo(f"{'ID':<20} {'Name':<25} {'IP':<18} {'Type':<15} {'Section':<15} {'Enabled'}")
        click.echo("-" * 100)
        for row in rows:
            click.echo(
                f"{row['id']:<20} {row['name']:<25} {row['ip_address']:<18} "
                f"{row['asset_type']:<15} {row['section_id']:<15} {'Yes' if row['enabled'] else 'No'}"
            )

    run_async(_run())


# ── add-credential ─────────────────────────────────────────────────────────────

@cli.command("add-credential")
@click.option("--asset-id", required=True, help="Asset ID to attach credential to")
@click.option("--username", required=True, help="SSH username")
@click.option("--auth-type", type=click.Choice(["key", "password"]), required=True)
@click.option("--key-file", default=None, help="Path to SSH private key file (for auth-type=key)")
@click.option("--password", default=None, help="SSH password (for auth-type=password)")
@click.option("--port", default=22, type=int, help="SSH port (default 22)")
def cmd_add_credential(
    asset_id: str,
    username: str,
    auth_type: str,
    key_file: str | None,
    password: str | None,
    port: int,
):
    """Encrypt and store an SSH credential in the database."""
    import aiosqlite

    if auth_type == "key":
        if not key_file:
            click.echo("Error: --key-file is required for auth-type=key", err=True)
            sys.exit(1)
        if not os.path.isfile(key_file):
            click.echo(f"Error: key file not found: {key_file}", err=True)
            sys.exit(1)
        with open(key_file, "r") as f:
            secret_plaintext = f.read()
    else:
        if not password:
            import getpass
            secret_plaintext = getpass.getpass("SSH Password: ")
        else:
            secret_plaintext = password

    encrypted_secret = _encrypt(secret_plaintext)

    async def _run():
        async with aiosqlite.connect(_get_db_path()) as db:
            await db.execute(
                """INSERT OR REPLACE INTO ssh_credentials
                   (asset_id, username, auth_type, secret, port)
                   VALUES (?, ?, ?, ?, ?)""",
                (asset_id, username, auth_type, encrypted_secret, port),
            )
            await db.commit()

    run_async(_run())
    click.echo(f"Credential for asset '{asset_id}' stored (auth_type={auth_type}, user={username}, port={port}).")


if __name__ == "__main__":
    cli()
