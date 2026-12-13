#!/usr/bin/env python3
"""Cross-platform environment initializer for jmeter-ai-agent headless deployments.

Generates cryptographically strong random Bearer tokens and writes `.env` plus an
optional `.env.bench` template for `BENCH_*` target credentials without requiring
`openssl` or platform-specific shell syntax (works on Linux, macOS, and Windows).

Usage:
    python scripts/init_env.py
    python scripts/init_env.py --with-admin-token
    python scripts/init_env.py --output-dir /path/to/deploy --force
"""

from __future__ import annotations

import argparse
import os
import secrets
import stat
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

_BENCH_TEMPLATE = """# ==============================================================================
# Optional benchmark target credentials & proxy settings (.env.bench)
# Mounted automatically by docker-compose.yml (required: false) and gitignored.
# Referenced by env var name via api_key_env (e.g. BENCH_LLM_API_KEY).
# Never commit this file or real secrets to Git!
# ==============================================================================

BENCH_LLM_API_KEY=
BENCH_MCP_TOKEN=
BENCH_USE_ENV_PROXY=false
"""


def _write_secret_file(path: Path, content: str) -> None:
    """Write sensitive file atomically with owner-only (0600) permissions before writing bytes."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.tmp.")
    tmp_path = Path(tmp_name)
    fd_owned = False
    try:
        if os.name == "posix":
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fd_owned = True
        with fh:
            fh.write(content)
            fh.flush()
        os.replace(tmp_path, path)
        if os.name == "posix":
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        if not fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _render_env_content(
    example_text: str,
    *,
    mcp_token: str,
    approval_token: str,
    admin_token: str | None = None,
) -> str:
    lines: list[str] = []
    for line in example_text.splitlines():
        if line.startswith("MCP_API_TOKENS="):
            lines.append(f'MCP_API_TOKENS=["{mcp_token}"]')
        elif line.startswith("APPROVAL_API_TOKEN="):
            lines.append(f"APPROVAL_API_TOKEN={approval_token}")
        elif line.startswith("APPROVAL_API_TOKENS="):
            lines.append(f'APPROVAL_API_TOKENS=["{approval_token}"]')
        elif admin_token and line.startswith("ADMIN_API_TOKENS="):
            lines.append(f'ADMIN_API_TOKENS=["{admin_token}"]')
        else:
            lines.append(line)
    return "\n".join(lines) + "\n"


def _mask(token: str) -> str:
    if len(token) <= 8:
        return "***"
    return f"{token[:4]}...{token[-4:]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate strong random tokens and initialize .env / .env.bench for jmeter-ai-agent.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT,
        help="Target directory for .env and .env.bench (defaults to repository root).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing .env / .env.bench files.",
    )
    parser.add_argument(
        "--with-admin-token",
        action="store_true",
        help="Also generate a separate random token for ADMIN_API_TOKENS.",
    )
    parser.add_argument(
        "--no-bench-file",
        action="store_true",
        help="Skip creating the optional .env.bench template.",
    )
    args = parser.parse_args(argv)

    out_dir: Path = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    env_path = out_dir / ".env"
    bench_path = out_dir / ".env.bench"
    example_path = REPO_ROOT / ".env.example"

    if not example_path.is_file():
        raise SystemExit(f"Template not found: {example_path}")

    mcp_token = secrets.token_hex(24)
    approval_token = secrets.token_hex(24)
    admin_token = secrets.token_hex(24) if args.with_admin_token else None

    if env_path.exists() and not args.force:
        print(f"[skip] {env_path} already exists (pass --force to regenerate).")
    else:
        rendered = _render_env_content(
            example_path.read_text(encoding="utf-8"),
            mcp_token=mcp_token,
            approval_token=approval_token,
            admin_token=admin_token,
        )
        _write_secret_file(env_path, rendered)
        print(f"[ok]   Wrote {env_path}")
        print(f"       MCP_API_TOKENS[0]     = {_mask(mcp_token)} (48 hex chars)")
        print(f"       APPROVAL_API_TOKENS[0]= {_mask(approval_token)} (48 hex chars)")
        if admin_token:
            print(f"       ADMIN_API_TOKENS[0]   = {_mask(admin_token)} (48 hex chars)")

    if not args.no_bench_file:
        if bench_path.exists() and not args.force:
            print(f"[skip] {bench_path} already exists (pass --force to overwrite).")
        else:
            _write_secret_file(bench_path, _BENCH_TEMPLATE)
            print(f"[ok]   Wrote {bench_path} (populate BENCH_LLM_API_KEY / BENCH_MCP_TOKEN as needed)")

    print("\nNext steps:")
    print("  1. Copy jmeter-agent-backend/policy.example.yaml -> ./policy.yaml and review allowed_hosts.")
    print("  2. Set POLICY_HOST_PATH=./policy.yaml in .env for production.")
    print("  3. Start headless backend: docker compose up -d")
    print("  4. Optional read-only console: docker compose --profile ui up -d")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
