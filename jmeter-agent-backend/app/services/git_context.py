"""Read-only Git change context correlator for performance regression attribution.

Supports two safe paths:
1. Structured metadata supplied by CI/MCP callers (sanitized and persisted in ``context_snapshot['git']``).
2. Controlled local read-only ``git`` inspection (``log`` / ``diff --stat`` / ``diff``) with strict
   SHA validation, argument-injection guards, ``shell=False``, and 16 KB bounded diff streaming.
"""
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field

from app.core.config import settings

logger = logging.getLogger(__name__)

_SHA_RE = re.compile(r'^[0-9a-fA-F]{7,40}$')
_SAFE_SLUG_RE = re.compile(r'^[A-Za-z0-9._/@:-]{1,200}$')
MAX_DIFF_EXCERPT_BYTES = 16 * 1024
MAX_DIFF_STAT_BYTES = 4 * 1024
MAX_NAME_ONLY_BYTES = 64 * 1024
MAX_CHANGED_FILES = 200
MAX_COMMIT_MESSAGE_LEN = 500
GIT_SUBPROCESS_TIMEOUT_SECONDS = 10
_MAX_STDERR_BYTES = 4 * 1024
_TRUNCATION_SUFFIX = '\n... [truncated]'

_GIT_ENV_STRIP = frozenset({
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_INDEX_FILE',
    'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_COMMON_DIR',
    'GIT_EXTERNAL_DIFF',
})


def _clean_git_env() -> dict[str, str]:
    """Return a copy of os.environ stripped of Git repo-location and external-diff overrides."""
    return {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}


class GitChangeContext(BaseModel):
    repo_slug: str = ''
    branch: str = ''
    git_sha: str = ''
    base_sha: str = ''
    pr_number: Optional[int] = None
    commit_message: str = ''
    changed_files: list[str] = Field(default_factory=list)
    diff_stat: str = ''
    diff_excerpt: str = ''


def validate_git_sha(sha: str, *, field_name: str = 'sha') -> str:
    """Validate a Git commit SHA (7-40 hex chars) and block argument/command injection."""
    if not isinstance(sha, str):
        raise ValueError(f'{field_name} must be a string')
    cleaned = sha.strip()
    if not cleaned:
        raise ValueError(f'{field_name} must not be empty')
    if cleaned.startswith('-'):
        raise ValueError(f'{field_name} must not start with "-"')
    if not _SHA_RE.fullmatch(cleaned):
        raise ValueError(f'{field_name} must be a 7-40 character hexadecimal Git commit SHA')
    return cleaned.lower()


def _clip_utf8(text: str, max_bytes: int) -> str:
    if not text:
        return ''
    encoded = text.encode('utf-8', errors='replace')
    if len(encoded) <= max_bytes:
        return text
    budget = max(0, max_bytes - len(_TRUNCATION_SUFFIX.encode('utf-8')))
    clipped = encoded[:budget].decode('utf-8', errors='ignore')
    return clipped + _TRUNCATION_SUFFIX


def sanitize_git_context(raw: dict[str, Any] | GitChangeContext | None) -> Optional[dict[str, Any]]:
    """Validate and sanitize caller-provided Git metadata before persisting in context_snapshot."""
    if raw is None:
        return None
    data = raw.model_dump() if isinstance(raw, GitChangeContext) else raw
    if not isinstance(data, dict):
        raise ValueError('git_context must be a JSON object')

    git_sha = str(data.get('git_sha') or '').strip()
    if git_sha:
        git_sha = validate_git_sha(git_sha, field_name='git_sha')

    base_sha = str(data.get('base_sha') or '').strip()
    if base_sha:
        base_sha = validate_git_sha(base_sha, field_name='base_sha')

    repo_slug = str(data.get('repo_slug') or '').strip()
    if repo_slug and not _SAFE_SLUG_RE.fullmatch(repo_slug):
        raise ValueError('repo_slug contains invalid characters')

    branch = str(data.get('branch') or '').strip()
    if branch:
        if branch.startswith('-') or any(ch.isspace() or ord(ch) < 32 for ch in branch) or len(branch) > 200:
            raise ValueError('branch contains invalid characters')

    pr_raw = data.get('pr_number')
    pr_number: Optional[int] = None
    if pr_raw is not None and pr_raw != '':
        if isinstance(pr_raw, bool) or not isinstance(pr_raw, int) or pr_raw <= 0:
            raise ValueError('pr_number must be a positive integer')
        pr_number = pr_raw

    commit_message = str(data.get('commit_message') or '').strip()[:MAX_COMMIT_MESSAGE_LEN]

    raw_files = data.get('changed_files') or []
    if not isinstance(raw_files, list):
        raise ValueError('changed_files must be a list of file paths')
    changed_files: list[str] = []
    for item in raw_files[:MAX_CHANGED_FILES]:
        if not isinstance(item, str):
            continue
        cleaned_path = item.strip()
        if not cleaned_path or cleaned_path.startswith('-') or '\x00' in cleaned_path:
            continue
        if cleaned_path not in changed_files:
            changed_files.append(cleaned_path[:500])

    diff_stat = _clip_utf8(str(data.get('diff_stat') or ''), MAX_DIFF_STAT_BYTES)
    diff_excerpt = _clip_utf8(str(data.get('diff_excerpt') or ''), MAX_DIFF_EXCERPT_BYTES)

    ctx = GitChangeContext(
        repo_slug=repo_slug,
        branch=branch,
        git_sha=git_sha,
        base_sha=base_sha,
        pr_number=pr_number,
        commit_message=commit_message,
        changed_files=changed_files,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
    )
    return ctx.model_dump()


def _resolve_repo_root(repo_root: Optional[str] = None) -> Path:
    configured = (repo_root if repo_root is not None else getattr(settings, 'GIT_REPO_ROOT', '')) or ''
    if not configured.strip():
        raise ValueError('GIT_REPO_ROOT is not configured for local git inspection')
    try:
        resolved = Path(configured).expanduser().resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError(f'Git repository root not found: {configured}') from exc
    except OSError as exc:
        raise ValueError(f'Failed to resolve Git repository root {configured}: {exc}') from exc
    if not resolved.is_dir():
        raise ValueError(f'Git repository root is not a directory: {resolved}')
    return resolved


def _run_git_readonly(
    repo_path: Path,
    args: list[str],
    *,
    max_stdout_bytes: Optional[int] = None,
) -> str:
    """Execute a strictly read-only git subcommand with shell=False, clean env, and optional bounded capture."""
    if not args:
        raise ValueError('Empty git command')
    allowed_subcommands = {'rev-parse', 'log', 'diff', 'diff-tree', 'show'}
    if args[0] not in allowed_subcommands:
        raise ValueError(f'Disallowed git subcommand: {args[0]}')

    cmd = ['git', '-C', str(repo_path), *args]
    env = _clean_git_env()

    if max_stdout_bytes is None:
        proc = subprocess.run(
            cmd,
            shell=False,
            env=env,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=GIT_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or '').strip().splitlines()
            msg = err[0][:200] if err else f'git exited with code {proc.returncode}'
            raise ValueError(f'git {args[0]} failed: {msg}')
        return proc.stdout

    # Cross-platform deadline-enforced bounded streaming capture for stdout & stderr
    deadline = time.monotonic() + GIT_SUBPROCESS_TIMEOUT_SECONDS
    proc_p = subprocess.Popen(
        cmd,
        shell=False,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    truncated = False
    limit = max(256, int(max_stdout_bytes))

    def _read_stdout() -> None:
        nonlocal truncated
        assert proc_p.stdout is not None
        total = 0
        try:
            while True:
                chunk = proc_p.stdout.read(min(4096, limit + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > limit:
                    truncated = True
                    try:
                        proc_p.stdout.close()
                    except OSError:
                        pass
                    try:
                        proc_p.terminate()
                    except OSError:
                        pass
                    break
        except OSError:
            pass

    def _read_stderr() -> None:
        assert proc_p.stderr is not None
        total_err = 0
        try:
            while True:
                chunk = proc_p.stderr.read(4096)
                if not chunk:
                    break
                if total_err < _MAX_STDERR_BYTES:
                    keep = chunk[: _MAX_STDERR_BYTES - total_err]
                    stderr_chunks.append(keep)
                    total_err += len(keep)
        except OSError:
            pass

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()
    try:
        remaining = max(0.0, deadline - time.monotonic())
        t_out.join(timeout=remaining)
        if t_out.is_alive():
            try:
                proc_p.kill()
            except OSError:
                pass
            proc_p.wait()
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            raise subprocess.TimeoutExpired(cmd, GIT_SUBPROCESS_TIMEOUT_SECONDS)

        remaining = max(0.0, deadline - time.monotonic())
        try:
            returncode = proc_p.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            try:
                proc_p.kill()
            except OSError:
                pass
            proc_p.wait()
            t_err.join(timeout=1.0)
            raise

        remaining = max(0.0, deadline - time.monotonic())
        t_err.join(timeout=max(0.1, remaining))
        if t_err.is_alive():
            try:
                proc_p.kill()
            except OSError:
                pass
            proc_p.wait()
            raise subprocess.TimeoutExpired(cmd, GIT_SUBPROCESS_TIMEOUT_SECONDS)
    finally:
        if proc_p.poll() is None:
            try:
                proc_p.kill()
            except OSError:
                pass
            try:
                proc_p.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if proc_p.stdout:
            try:
                proc_p.stdout.close()
            except OSError:
                pass
        if proc_p.stderr:
            try:
                proc_p.stderr.close()
            except OSError:
                pass

    raw_bytes = b''.join(chunks)
    if not truncated and returncode != 0:
        err_text = b''.join(stderr_chunks).decode('utf-8', errors='replace').strip()
        err_lines = err_text.splitlines()
        msg = err_lines[0][:200] if err_lines else f'git exited with code {returncode}'
        raise ValueError(f'git {args[0]} failed: {msg}')

    if truncated:
        budget = max(0, limit - len(_TRUNCATION_SUFFIX.encode('utf-8')))
        return raw_bytes[:budget].decode('utf-8', errors='ignore') + _TRUNCATION_SUFFIX
    return _clip_utf8(raw_bytes.decode('utf-8', errors='replace'), limit)


def inspect_git_changes(
    *,
    head_sha: Optional[str] = None,
    base_sha: Optional[str] = None,
    repo_root: Optional[str] = None,
    max_diff_bytes: int = MAX_DIFF_EXCERPT_BYTES,
) -> GitChangeContext:
    """Inspect read-only Git commit/diff context between ``base_sha`` and ``head_sha``."""
    repo_path = _resolve_repo_root(repo_root)
    safe_head = validate_git_sha(head_sha, field_name='head_sha') if head_sha else ''
    safe_base = validate_git_sha(base_sha, field_name='base_sha') if base_sha else ''

    if not safe_head:
        resolved_head = _run_git_readonly(repo_path, ['rev-parse', 'HEAD']).strip()
        safe_head = validate_git_sha(resolved_head, field_name='head_sha')

    branch = ''
    try:
        branch = _run_git_readonly(repo_path, ['rev-parse', '--abbrev-ref', 'HEAD']).strip()
    except ValueError:
        branch = ''

    commit_message = ''
    try:
        commit_message = _run_git_readonly(
            repo_path, ['log', '-1', '--pretty=%s', safe_head]
        ).strip()[:MAX_COMMIT_MESSAGE_LEN]
    except ValueError:
        commit_message = ''

    changed_files: list[str] = []
    diff_stat = ''
    diff_excerpt = ''
    cap_bytes = max(256, min(int(max_diff_bytes), MAX_DIFF_EXCERPT_BYTES))

    if safe_base:
        rev_range = f'{safe_base}..{safe_head}'
        names_out = _run_git_readonly(
            repo_path,
            ['diff', '--name-only', rev_range, '--'],
            max_stdout_bytes=MAX_NAME_ONLY_BYTES,
        )
        if names_out.endswith(_TRUNCATION_SUFFIX):
            names_out = names_out[:-len(_TRUNCATION_SUFFIX)]
            names_out = names_out.rsplit('\n', 1)[0] if '\n' in names_out else ''
        changed_files = [line.strip() for line in names_out.splitlines() if line.strip()][:MAX_CHANGED_FILES]
        diff_stat = _clip_utf8(
            _run_git_readonly(
                repo_path,
                ['diff', '--stat', rev_range, '--'],
                max_stdout_bytes=MAX_DIFF_STAT_BYTES,
            ).strip(),
            MAX_DIFF_STAT_BYTES,
        )
        diff_excerpt = _run_git_readonly(
            repo_path,
            ['diff', '--no-color', '--no-ext-diff', '--no-textconv', rev_range, '--'],
            max_stdout_bytes=cap_bytes,
        )
    else:
        names_out = _run_git_readonly(
            repo_path,
            ['diff-tree', '--no-commit-id', '--name-only', '-r', safe_head],
            max_stdout_bytes=MAX_NAME_ONLY_BYTES,
        )
        if names_out.endswith(_TRUNCATION_SUFFIX):
            names_out = names_out[:-len(_TRUNCATION_SUFFIX)]
            names_out = names_out.rsplit('\n', 1)[0] if '\n' in names_out else ''
        changed_files = [line.strip() for line in names_out.splitlines() if line.strip()][:MAX_CHANGED_FILES]
        diff_stat = _clip_utf8(
            _run_git_readonly(
                repo_path,
                ['show', '--stat', '--format=', safe_head],
                max_stdout_bytes=MAX_DIFF_STAT_BYTES,
            ).strip(),
            MAX_DIFF_STAT_BYTES,
        )
        diff_excerpt = _run_git_readonly(
            repo_path,
            ['show', '--no-color', '--no-ext-diff', '--no-textconv', '--format=', safe_head],
            max_stdout_bytes=cap_bytes,
        )

    return GitChangeContext(
        branch=branch,
        git_sha=safe_head,
        base_sha=safe_base,
        commit_message=commit_message,
        changed_files=changed_files,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
    )


def format_for_prompt(git_info: Optional[dict[str, Any]], *, include_diff_excerpt: bool = False) -> str:
    """Format Git change metadata for analysis prompts and reports.

    Raw source-code ``diff_excerpt`` is omitted by default so unredacted code lines
    are not automatically exported to external LLM providers unless explicitly requested.
    """
    if not git_info or not isinstance(git_info, dict):
        return ''
    sha = git_info.get('git_sha') or ''
    base_sha = git_info.get('base_sha') or ''
    raw_files = git_info.get('changed_files')
    files = [str(f) for f in raw_files] if isinstance(raw_files, list) else []
    stat = git_info.get('diff_stat') or ''
    msg = git_info.get('commit_message') or ''
    excerpt = (
        _clip_utf8(str(git_info.get('diff_excerpt') or ''), MAX_DIFF_EXCERPT_BYTES)
        if include_diff_excerpt
        else ''
    )
    if not any((sha, base_sha, files, stat, msg, excerpt)):
        return ''
    lines = ['## 代码变更上下文（Git Diff，确定性采集）']
    if base_sha and sha:
        lines.append(f'- Commit 区间：{base_sha[:10]} → {sha[:10]}')
    elif sha:
        lines.append(f'- Commit SHA：{sha[:10]}')
    if git_info.get('pr_number'):
        lines.append(f"- PR：#{git_info['pr_number']}")
    if msg:
        lines.append(f'- 提交说明：{msg}')
    if files:
        lines.append(f"- 变更文件（{len(files)} 个）：" + '、'.join(files[:20]))
    if stat:
        lines.append(f'- Diff 统计：\n{stat}')
    if excerpt:
        lines.append(f'- Diff 片段（已截断至 16KB）：\n```diff\n{excerpt}\n```')
    return '\n'.join(lines)
