"""Test data management — CSV upload, list, delete for data-driven testing."""

import asyncio
import logging
import os
import uuid
import shutil
import tempfile
from typing import Optional
from app.core.errors import ServiceError
from fastapi import APIRouter, HTTPException, UploadFile, File, Query

from app.core.config import settings
from app.core.ids import validate_id

router = APIRouter(tags=["test-data"])
logger = logging.getLogger(__name__)

TEST_DATA_DIR = os.path.join(settings.BASE_DIR, "test_data")
UPLOAD_CHUNK_BYTES = 1024 * 1024
os.makedirs(TEST_DATA_DIR, exist_ok=True)


def _data_path(path: str, *, write: bool = False) -> str:
    """Resolve the real target before testing the data-directory boundary."""
    root = os.path.normcase(os.path.realpath(TEST_DATA_DIR))
    if "\x00" in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    try:
        target = os.path.realpath(path)
    except (ValueError, OSError):
        raise HTTPException(status_code=400, detail="Invalid path") from None
    try:
        allowed = os.path.commonpath([root, os.path.normcase(target)]) == root
    except ValueError:
        allowed = False
    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")
    return target


async def _read_bounded_upload(file: UploadFile):
    """Read an upload in bounded chunks and spill larger bodies to disk."""
    limit = settings.TEST_DATA_MAX_UPLOAD_BYTES
    spool = tempfile.SpooledTemporaryFile(max_size=min(UPLOAD_CHUNK_BYTES, limit), mode="w+b")
    total = 0
    try:
        while True:
            # Read one byte beyond the remaining budget so an exact-limit file
            # can be distinguished from an oversized one without an unbounded read.
            chunk = await file.read(min(UPLOAD_CHUNK_BYTES, limit - total + 1))
            if not chunk:
                await asyncio.to_thread(spool.seek, 0)
                return spool
            total += len(chunk)
            if total > limit:
                raise HTTPException(
                    status_code=413,
                    detail=f"CSV file exceeds the configured upload limit of {limit} bytes",
                )
            await asyncio.to_thread(spool.write, chunk)
    except BaseException:
        spool.close()
        raise


def _copy_upload_exclusive(spool, filepath: str):
    """Copy without overwriting a file created by a concurrent upload."""
    created = False
    try:
        spool.seek(0)
        with open(filepath, "xb") as destination:
            created = True
            shutil.copyfileobj(spool, destination, length=UPLOAD_CHUNK_BYTES)
    except FileExistsError:
        raise
    except BaseException:
        if created:
            try:
                os.remove(filepath)
            except OSError:
                pass
        raise


async def _copy_upload_cancellable(spool, filepath: str):
    """Keep the spool alive until a worker-thread copy has really stopped."""
    task = asyncio.create_task(asyncio.to_thread(_copy_upload_exclusive, spool, filepath))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        created = False
        try:
            await task
            created = True
        except FileExistsError:
            pass
        except Exception:
            # The copy helper removes partial output before surfacing its error.
            pass
        if created:
            try:
                os.remove(filepath)
            except FileNotFoundError:
                pass
            except OSError as error:
                logger.warning("Could not remove cancelled CSV upload %s: %s", filepath, error)
        raise


def _inspect_csv(filepath: str):
    with open(filepath, "r", encoding="utf-8", errors="ignore") as stream:
        first_line = stream.readline().strip()
        columns = first_line.split(",") if first_line else []
        row_count = sum(1 for _ in stream)
    return columns, row_count, os.path.getsize(filepath)


@router.post("/data/upload")
async def upload_csv(
    file: UploadFile = File(..., description="CSV file for data-driven testing"),
    project_id: str = "default",
):
    """Upload a CSV file for use in data-driven JMeter tests.

    The file is saved to test_data/{project_id}/ and can be referenced
    in JMX test plans via CSV DataSet Config.
    """
    filename = file.filename or ""
    if not filename.endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files are supported")

    from app.services.execution_lifecycle import validate_id
    try:
        validate_id(project_id)
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied") from None
    project_dir = _data_path(os.path.join(TEST_DATA_DIR, project_id), write=True)

    # Sanitize filename
    safe_name = filename.replace("..", "").replace("/", "").replace("\\", "").strip()
    stem, ext = os.path.splitext(safe_name)
    if (
        ext != ".csv"
        or not stem.strip(". ")
        or any(ord(ch) < 32 for ch in safe_name)
    ):
        raise HTTPException(status_code=400, detail="Invalid CSV filename")
    filepath = _data_path(os.path.join(project_dir, safe_name), write=True)
    if os.path.exists(filepath):
        base, ext = os.path.splitext(safe_name)
        safe_name = f"{base}_{str(uuid.uuid4())[:6]}{ext}"
        filepath = _data_path(os.path.join(project_dir, safe_name), write=True)

    spool = await _read_bounded_upload(file)
    try:
        # Body streaming may yield while membership or filesystem aliases change.
        project_dir = _data_path(project_dir, write=True)
        os.makedirs(project_dir, exist_ok=True)
        while True:
            filepath = _data_path(os.path.join(project_dir, safe_name), write=True)
            try:
                await _copy_upload_cancellable(spool, filepath)
                break
            except FileExistsError:
                base, ext = os.path.splitext(safe_name)
                safe_name = f"{base}_{str(uuid.uuid4())[:6]}{ext}"

        columns, row_count, size_bytes = await asyncio.to_thread(_inspect_csv, filepath)
    finally:
        spool.close()

    return {
        "filename": safe_name,
        "filepath": filepath,
        "project_id": project_id,
        "size_bytes": size_bytes,
        "row_count": row_count,
        "columns": columns,
        "message": f"CSV file uploaded: {safe_name} ({row_count} rows, {size_bytes} bytes)",
    }


MAX_PREVIEW_BYTES = 512 * 1024


def _scan_data_files(project_id: Optional[str]) -> list[dict]:
    files = []
    base_dir = TEST_DATA_DIR

    if project_id:
        search_dirs = [_data_path(os.path.join(base_dir, project_id))]
    else:
        search_dirs = []
        if os.path.exists(base_dir):
            try:
                base_items = os.listdir(base_dir)
            except FileNotFoundError:
                base_items = []
            for item in base_items:
                item_path = os.path.join(base_dir, item)
                if os.path.isdir(item_path):
                    try:
                        search_dirs.append(_data_path(item_path))
                    except (HTTPException, ServiceError) as error:
                        if error.status_code not in (403, 404):
                            raise
                        continue

    for search_dir in search_dirs:
        if not os.path.isdir(search_dir):
            continue
        pid = os.path.basename(search_dir)
        try:
            fnames = os.listdir(search_dir)
        except FileNotFoundError:
            continue
        for fname in fnames:
            if fname.endswith(".csv"):
                try:
                    fpath = _data_path(os.path.join(search_dir, fname))
                except (HTTPException, ServiceError) as error:
                    if error.status_code not in (403, 404):
                        raise
                    continue
                if not os.path.isfile(fpath):
                    continue
                try:
                    stat = os.stat(fpath)
                except FileNotFoundError:
                    continue
                files.append({
                    "filename": fname,
                    "filepath": fpath,
                    "project_id": pid,
                    "size_bytes": stat.st_size,
                    "modified": stat.st_mtime,
                })

    return sorted(files, key=lambda f: f["modified"], reverse=True)


def _read_csv_preview(filepath: str, rows: int, max_bytes: int = MAX_PREVIEW_BYTES) -> tuple[str, list[str]]:
    with open(filepath, "rb") as f:
        raw = f.read(max_bytes)
    text = raw.decode("utf-8", errors="ignore")
    lines = text.splitlines()
    if not lines:
        return "", []
    header = lines[0].strip()
    preview_lines = [line.strip() for line in lines[1 : 1 + rows] if line.strip()]
    return header, preview_lines


@router.get("/data/files")
async def list_data_files(
    project_id: Optional[str] = Query(None, description="Filter by project"),
):
    """List all uploaded CSV test data files."""
    if project_id:
        try:
            project_id = validate_id(project_id)
        except ValueError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
    files = await asyncio.to_thread(_scan_data_files, project_id)
    return {"files": files}


@router.get("/data/preview")
async def preview_csv(
    filepath: str = Query(..., description="Full path to the CSV file"),
    rows: int = Query(10, ge=1, le=100, description="Number of rows to preview"),
):
    """Preview the first N rows of a CSV file."""
    filepath = _data_path(filepath)
    if not os.path.isfile(filepath):
        raise HTTPException(status_code=404, detail="File not found")
    if not filepath.endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files can be previewed via this endpoint")

    try:
        header, preview_lines = await asyncio.to_thread(_read_csv_preview, filepath, rows)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="File not found") from error

    return {
        "filepath": filepath,
        "header": header,
        "columns": header.split(","),
        "rows": [line.split(",") for line in preview_lines],
        "preview_count": len(preview_lines),
    }


@router.delete("/data/files")
async def delete_data_file(
    filepath: str = Query(..., description="Full path to the CSV file"),
):
    """Delete an uploaded CSV file."""
    filepath = _data_path(filepath, write=True)
    if not os.path.isfile(filepath):
        raise HTTPException(status_code=404, detail="File not found")
    if not filepath.endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files can be deleted via this endpoint")

    try:
        os.remove(filepath)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="File not found") from error
    return {"message": f"Deleted: {os.path.basename(filepath)}"}
