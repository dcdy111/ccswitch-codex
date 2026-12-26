#!/usr/bin/env python3
"""手动统一 CC Switch 当前供应商与 Codex 本地聊天记录。"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

try:
    from compression import zstd as _stdlib_zstd  # type: ignore[import-not-found]
except ImportError:
    _stdlib_zstd = None

try:
    import zstandard as _zstandard  # type: ignore[import-not-found]
except ImportError:
    _zstandard = None

try:
    import tomllib as _tomllib  # type: ignore[import-not-found]
except ImportError:
    _tomllib = None


STATE_DB_PATTERN = re.compile(r"^state_(\d+)\.sqlite$", re.IGNORECASE)
PROVIDER_BUCKET_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
TOP_LEVEL_PROVIDER_RE = re.compile(
    r"""^\s*model_provider\s*=\s*(?:"([^"\r\n]+)"|'([^'\r\n]+)')\s*(?:#.*)?$"""
)
TABLE_HEADER_RE = re.compile(r"^\s*\[")


@dataclass(frozen=True)
class SyncPaths:
    cc_switch_dir: Path
    codex_dir: Path
    cc_switch_db: Path
    cc_switch_settings: Path
    codex_state_db: Path
    backup_db: Path


@dataclass(frozen=True)
class Provider:
    provider_id: str
    name: str
    bucket: str


@dataclass(frozen=True)
class RolloutEdit:
    path: Path
    first_line: bytes
    is_zst: bool = False


@dataclass(frozen=True)
class RolloutScanResult:
    edits: list[RolloutEdit]
    missing: int
    skipped_zst: int
    skipped_external: int
    skipped_symlinks: int
    unreadable: int


def strip_win_long_prefix(path_text: str) -> str:
    if path_text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_text[8:]
    if path_text.startswith("\\\\?\\"):
        return path_text[4:]
    return path_text


def normalize_path_key(path_text: str) -> str:
    cleaned = strip_win_long_prefix(path_text.strip())
    return os.path.normcase(os.path.normpath(os.path.abspath(cleaned)))


def to_os_path(path: Path) -> str:
    text = str(path)
    if os.name == "nt" and len(text) >= 248 and not text.startswith("\\\\?\\"):
        abs_text = os.path.abspath(text)
        if abs_text.startswith("\\\\"):
            return "\\\\?\\UNC\\" + abs_text[2:]
        return "\\\\?\\" + abs_text
    return text


def is_path_within(path: Path, base_dir: Path) -> bool:
    try:
        resolved_path = os.path.normcase(os.path.realpath(strip_win_long_prefix(str(path))))
        resolved_base = os.path.normcase(os.path.realpath(strip_win_long_prefix(str(base_dir))))
        return os.path.commonpath([resolved_path, resolved_base]) == resolved_base
    except ValueError:
        return False


def has_symlink_component(path: Path, stop_at: Path) -> bool:
    try:
        stop_norm = os.path.normcase(os.path.normpath(os.path.abspath(strip_win_long_prefix(str(stop_at)))))
        current = Path(os.path.abspath(strip_win_long_prefix(str(path))))
        while True:
            if current.is_symlink():
                return True
            curr_norm = os.path.normcase(os.path.normpath(str(current)))
            if curr_norm == stop_norm or current.parent == current:
                break
            current = current.parent
    except OSError:
        return True
    return False


def detect_state_db(codex_dir: Path, explicit_state_db: str | None = None) -> Path:
    if explicit_state_db:
        return Path(explicit_state_db).expanduser()

    env_state_db = os.environ.get("CODEX_HISTORY_STATE_DB", "").strip()
    if env_state_db:
        return Path(env_state_db).expanduser()

    candidates: list[tuple[int, Path]] = []
    if codex_dir.is_dir():
        for entry in codex_dir.iterdir():
            if not entry.is_file():
                continue
            match = STATE_DB_PATTERN.match(entry.name)
            if match:
                candidates.append((int(match.group(1)), entry))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    return codex_dir / "state_5.sqlite"


def resolve_paths(
    cc_switch_dir: str | None = None,
    codex_dir: str | None = None,
    state_db: str | None = None,
) -> SyncPaths:
    home = Path.home()
    cc_dir = Path(
        cc_switch_dir
        if cc_switch_dir
        else os.environ.get("CODEX_HISTORY_CC_SWITCH_DIR", str(home / ".cc-switch"))
    ).expanduser()
    cx_dir = Path(
        codex_dir
        if codex_dir
        else os.environ.get("CODEX_HISTORY_CODEX_DIR", str(home / ".codex"))
    ).expanduser()
    db_path = detect_state_db(cx_dir, state_db)
    backup_db = cx_dir / "history-sync-backup" / db_path.name
    return SyncPaths(
        cc_switch_dir=cc_dir,
        codex_dir=cx_dir,
        cc_switch_db=cc_dir / "cc-switch.db",
        cc_switch_settings=cc_dir / "settings.json",
        codex_state_db=db_path,
        backup_db=backup_db,
    )


def connect_readonly(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=30)
    con.execute("PRAGMA busy_timeout = 30000")
    return con


def connect_readwrite(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("PRAGMA busy_timeout = 30000")
    return con


def read_json(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as file:
            value = json.load(file)
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def parse_top_level_model_provider(config_text: str) -> str | None:
    if not config_text or not config_text.strip():
        return None

    if _tomllib is not None:
        try:
            parsed = _tomllib.loads(config_text)
            if isinstance(parsed, dict):
                value = parsed.get("model_provider")
                if isinstance(value, str) and value.strip():
                    return value.strip()
                return None
        except Exception:
            pass

    for raw_line in config_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if TABLE_HEADER_RE.match(stripped):
            break
        match = TOP_LEVEL_PROVIDER_RE.match(raw_line)
        if match:
            value = (match.group(1) or match.group(2) or "").strip()
            if value:
                return value
    return None


def infer_bucket(provider_id: str, category: str, name: str, settings_config: str) -> str:
    if provider_id == "codex-official" or category.lower() == "official":
        return "openai"

    try:
        parsed = json.loads(settings_config or "{}")
        config_text = str(parsed.get("config") or "") if isinstance(parsed, dict) else ""
    except json.JSONDecodeError:
        config_text = settings_config or ""

    top_level_provider = parse_top_level_model_provider(config_text)
    if top_level_provider:
        return top_level_provider

    if "official" in name.lower():
        return "openai"
    return "custom"


def candidate_provider_ids(paths: SyncPaths) -> list[str]:
    candidates: list[str] = []
    if paths.cc_switch_settings.exists():
        value = read_json(paths.cc_switch_settings).get("currentProviderCodex")
        if isinstance(value, str) and value.strip():
            candidates.append(value.strip())

    if paths.cc_switch_db.exists():
        with contextlib.closing(connect_readonly(paths.cc_switch_db)) as con:
            row = con.execute(
                "select id from providers where app_type='codex' and is_current=1 limit 1"
            ).fetchone()
            if row and str(row[0]).strip():
                db_id = str(row[0]).strip()
                if db_id not in candidates:
                    candidates.append(db_id)

    if not candidates:
        raise RuntimeError("无法读取 CC Switch 当前 Codex 供应商。请先在 CC Switch 中完成切换。")
    return candidates


def load_provider(paths: SyncPaths, explicit_bucket: str | None = None) -> Provider:
    if explicit_bucket is not None:
        bucket = explicit_bucket.strip()
        if not bucket or not PROVIDER_BUCKET_PATTERN.match(bucket):
            raise ValueError(
                f"无效的目标 model_provider：{explicit_bucket!r}（仅允许字母、数字、点、下划线和连字符）"
            )
        return Provider(provider_id="manual", name="Manual Override", bucket=bucket)

    if not paths.cc_switch_db.exists():
        raise FileNotFoundError(f"找不到 CC Switch 数据库：{paths.cc_switch_db}")

    candidates = candidate_provider_ids(paths)
    with contextlib.closing(connect_readonly(paths.cc_switch_db)) as con:
        for provider_id in candidates:
            row = con.execute(
                """
                select name, coalesce(category, ''), coalesce(settings_config, '')
                from providers
                where app_type='codex' and id=?
                limit 1
                """,
                (provider_id,),
            ).fetchone()
            if row:
                name, category, settings_config = (str(value or "") for value in row)
                return Provider(
                    provider_id=provider_id,
                    name=name or provider_id,
                    bucket=infer_bucket(provider_id, category, name, settings_config),
                )

    raise RuntimeError(f"CC Switch 中找不到当前供应商：{', '.join(candidates)}")


def detect_zstd_backend() -> str | None:
    if _stdlib_zstd is not None:
        return "stdlib"
    if _zstandard is not None:
        return "zstandard"
    if shutil.which("zstd"):
        return "cli"
    return None


def read_first_line_zst(path: Path, backend: str) -> bytes:
    os_path = to_os_path(path)
    if backend == "stdlib":
        with _stdlib_zstd.open(os_path, "rb") as file:
            return file.readline()
    if backend == "zstandard":
        dctx = _zstandard.ZstdDecompressor()
        with open(os_path, "rb") as raw, dctx.stream_reader(raw) as reader:
            buf = bytearray()
            while True:
                chunk = reader.read(8192)
                if not chunk:
                    break
                newline_idx = chunk.find(b"\n")
                if newline_idx != -1:
                    buf.extend(chunk[: newline_idx + 1])
                    break
                buf.extend(chunk)
            return bytes(buf)
    if backend == "cli":
        proc = subprocess.Popen(
            ["zstd", "-dc", "--", os_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert proc.stdout is not None
            first_line = proc.stdout.readline()
            return first_line
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
    raise RuntimeError(f"不支持的 zstd 后端：{backend}")


def decompress_zst_bytes(path: Path, backend: str) -> bytes:
    os_path = to_os_path(path)
    if backend == "stdlib":
        with open(os_path, "rb") as file:
            return _stdlib_zstd.decompress(file.read())
    if backend == "zstandard":
        dctx = _zstandard.ZstdDecompressor()
        with open(os_path, "rb") as raw, dctx.stream_reader(raw) as reader:
            return reader.read()
    if backend == "cli":
        result = subprocess.run(
            ["zstd", "-dc", "--", os_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace").strip()
            raise OSError(f"zstd 解压失败：{err or result.returncode}")
        return result.stdout
    raise RuntimeError(f"不支持的 zstd 后端：{backend}")


def compress_zst_to_file(data: bytes, target_path: Path, backend: str) -> None:
    os_target = to_os_path(target_path)
    if backend == "stdlib":
        with open(os_target, "wb") as file:
            file.write(_stdlib_zstd.compress(data))
        return
    if backend == "zstandard":
        cctx = _zstandard.ZstdCompressor()
        with open(os_target, "wb") as raw, cctx.stream_writer(raw) as writer:
            writer.write(data)
        return
    if backend == "cli":
        result = subprocess.run(
            ["zstd", "-q", "-f", "-o", os_target, "-"],
            input=data,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
        )
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace").strip()
            raise OSError(f"zstd 压缩失败：{err or result.returncode}")
        return
    raise RuntimeError(f"不支持的 zstd 后端：{backend}")


def compute_updated_first_line(first_line: bytes, target_bucket: str) -> bytes | None:
    if not first_line:
        return None

    bom = b"\xef\xbb\xbf" if first_line.startswith(b"\xef\xbb\xbf") else b""
    payload_bytes = first_line[len(bom) :].rstrip(b"\r\n")
    if first_line.endswith(b"\r\n"):
        newline = b"\r\n"
    elif first_line.endswith(b"\n"):
        newline = b"\n"
    else:
        newline = b"\n"

    try:
        event = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    payload = event.get("payload") if isinstance(event, dict) else None
    is_session_meta = isinstance(event, dict) and (
        event.get("type") == "session_meta"
        or (isinstance(payload, dict) and payload.get("type") == "session_meta")
    )
    if not isinstance(payload, dict) or not is_session_meta:
        return None
    if payload.get("model_provider") == target_bucket:
        return None

    payload["model_provider"] = target_bucket
    updated = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return bom + updated + newline


def rollout_edit(
    path: Path,
    target_bucket: str,
    zstd_backend: str | None = None,
) -> tuple[RolloutEdit | None, str]:
    """返回 (RolloutEdit | None, status)，status 为 ok / skipped_zst / unreadable。"""
    is_zst = path.suffix.lower() == ".zst"
    if is_zst:
        if zstd_backend is None:
            return None, "skipped_zst"
        try:
            first_line = read_first_line_zst(path, zstd_backend)
        except OSError:
            return None, "unreadable"
    else:
        try:
            with open(to_os_path(path), "rb") as file:
                first_line = file.readline()
        except OSError:
            return None, "unreadable"

    updated = compute_updated_first_line(first_line, target_bucket)
    if updated is None:
        return None, "ok"
    return RolloutEdit(path=path, first_line=updated, is_zst=is_zst), "ok"


def iter_unindexed_rollouts(codex_dir: Path) -> Iterator[Path]:
    for subdir_name in ("sessions", "archived_sessions"):
        subdir = codex_dir / subdir_name
        if not subdir.is_dir() or subdir.is_symlink():
            continue
        for root, dirs, files in os.walk(subdir, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
            for filename in files:
                lower = filename.lower()
                if lower.endswith(".jsonl") or lower.endswith(".jsonl.zst"):
                    yield Path(root) / filename


def inspect_rollouts(
    con: sqlite3.Connection,
    paths: SyncPaths,
    target_bucket: str,
    *,
    has_rollout_path_col: bool,
    include_zst: bool,
    include_unindexed: bool,
    allow_external_paths: bool,
    zstd_backend: str | None,
) -> RolloutScanResult:
    missing = 0
    skipped_zst = 0
    skipped_external = 0
    skipped_symlinks = 0
    unreadable = 0
    seen: set[str] = set()
    candidates: list[Path] = []

    def register_candidate(path_obj: Path, from_db: bool) -> None:
        nonlocal missing, skipped_external, skipped_symlinks
        clean_path = Path(strip_win_long_prefix(str(path_obj)))
        key = normalize_path_key(str(clean_path))
        if key in seen:
            return
        seen.add(key)

        if not allow_external_paths:
            if has_symlink_component(clean_path, paths.codex_dir):
                skipped_symlinks += 1
                return
            if not is_path_within(clean_path, paths.codex_dir):
                skipped_external += 1
                return

        if clean_path.is_file():
            candidates.append(clean_path)
            return

        # Codex 新版本可能将旧 .jsonl 压缩为 .jsonl.zst，但数据库仍指向原 .jsonl 路径
        if from_db and clean_path.suffix.lower() != ".zst":
            zst_candidate = Path(str(clean_path) + ".zst")
            zst_key = normalize_path_key(str(zst_candidate))
            if zst_key not in seen and zst_candidate.is_file():
                seen.add(zst_key)
                if not allow_external_paths:
                    if has_symlink_component(zst_candidate, paths.codex_dir):
                        skipped_symlinks += 1
                        return
                    if not is_path_within(zst_candidate, paths.codex_dir):
                        skipped_external += 1
                        return
                candidates.append(zst_candidate)
                return

        if from_db:
            missing += 1

    if has_rollout_path_col:
        for (raw_path,) in con.execute("select rollout_path from threads where rollout_path is not null"):
            path_text = str(raw_path or "").strip()
            if not path_text:
                continue
            register_candidate(Path(path_text), from_db=True)

    if include_unindexed:
        for disk_path in iter_unindexed_rollouts(paths.codex_dir):
            register_candidate(disk_path, from_db=False)

    effective_backend = zstd_backend if include_zst else None
    edits: list[RolloutEdit] = []
    zst_candidates: list[Path] = []
    plain_candidates: list[Path] = []

    for candidate in candidates:
        if candidate.suffix.lower() == ".zst":
            if effective_backend is None:
                skipped_zst += 1
            else:
                zst_candidates.append(candidate)
        else:
            plain_candidates.append(candidate)

    for candidate in plain_candidates:
        edit, status = rollout_edit(candidate, target_bucket, None)
        if status == "unreadable":
            unreadable += 1
        elif edit is not None:
            edits.append(edit)

    if zst_candidates and effective_backend is not None:
        max_workers = min(8, os.cpu_count() or 4, len(zst_candidates))
        if effective_backend == "cli" and max_workers > 1:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                results = list(
                    executor.map(
                        lambda p: rollout_edit(p, target_bucket, effective_backend),
                        zst_candidates,
                    )
                )
        else:
            results = [rollout_edit(p, target_bucket, effective_backend) for p in zst_candidates]
        for edit, status in results:
            if status == "skipped_zst":
                skipped_zst += 1
            elif status == "unreadable":
                unreadable += 1
            elif edit is not None:
                edits.append(edit)

    return RolloutScanResult(
        edits=edits,
        missing=missing,
        skipped_zst=skipped_zst,
        skipped_external=skipped_external,
        skipped_symlinks=skipped_symlinks,
        unreadable=unreadable,
    )


def replace_first_line(edit: RolloutEdit, zstd_backend: str | None = None) -> None:
    os_path = to_os_path(edit.path)
    parent_dir = to_os_path(edit.path.parent)
    fd, temp_name = tempfile.mkstemp(prefix=edit.path.name + ".", suffix=".tmp", dir=parent_dir)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        if edit.is_zst:
            if zstd_backend is None:
                raise RuntimeError("缺少 zstd 支持，无法写入压缩会话文件。")
            raw = decompress_zst_bytes(edit.path, zstd_backend)
            newline_pos = raw.find(b"\n")
            rest = raw[newline_pos + 1 :] if newline_pos != -1 else b""
            updated_bytes = edit.first_line + rest
            compress_zst_to_file(updated_bytes, temp_path, zstd_backend)
            # 写入前校验压缩结果首行可正常解压
            verify_line = read_first_line_zst(temp_path, zstd_backend)
            if verify_line.rstrip(b"\r\n") != edit.first_line.rstrip(b"\r\n"):
                raise OSError("压缩后校验失败，已中止替换以保护原文件。")
        else:
            with open(os_path, "rb") as source, open(to_os_path(temp_path), "wb") as target:
                source.readline()
                target.write(edit.first_line)
                shutil.copyfileobj(source, target, length=1024 * 1024)

        try:
            shutil.copystat(os_path, to_os_path(temp_path))
        except OSError:
            pass
        os.replace(to_os_path(temp_path), os_path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def backup_database(state_db: Path, backup_db: Path) -> None:
    backup_db.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=backup_db.name + ".", suffix=".tmp", dir=str(backup_db.parent))
    os.close(fd)
    temp_backup = Path(temp_name)
    try:
        with contextlib.closing(connect_readwrite(state_db)) as source:
            with contextlib.closing(connect_readwrite(temp_backup)) as target:
                source.backup(target)
        os.replace(temp_backup, backup_db)
    finally:
        temp_backup.unlink(missing_ok=True)


def verify_sqlite_integrity(db_path: Path) -> None:
    with contextlib.closing(connect_readonly(db_path)) as con:
        row = con.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise RuntimeError(f"SQLite 完整性校验失败：{db_path} ({row})")


def restore_database(paths: SyncPaths, dry_run: bool) -> int:
    if not paths.backup_db.exists():
        raise FileNotFoundError(f"找不到备份数据库：{paths.backup_db}")

    verify_sqlite_integrity(paths.backup_db)
    print(f"备份文件：{paths.backup_db}")
    print(f"恢复目标：{paths.codex_state_db}")
    if dry_run:
        print("检查完成：备份文件完整性正常，未执行覆盖。")
        return 0

    paths.codex_state_db.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=paths.codex_state_db.name + ".restore.",
        suffix=".tmp",
        dir=str(paths.codex_state_db.parent),
    )
    os.close(fd)
    temp_target = Path(temp_name)
    try:
        with contextlib.closing(connect_readonly(paths.backup_db)) as source:
            with contextlib.closing(connect_readwrite(temp_target)) as target:
                source.backup(target)
        verify_sqlite_integrity(temp_target)

        os.replace(temp_target, paths.codex_state_db)
        # 清理残留 WAL/SHM，避免旧日志重放到恢复后的主库导致损坏
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(paths.codex_state_db) + suffix)
            if sidecar.exists():
                sidecar.unlink()
    finally:
        temp_target.unlink(missing_ok=True)

    print("数据库已从滚动备份安全恢复。")
    return 0


def get_threads_columns(con: sqlite3.Connection) -> set[str]:
    rows = con.execute("PRAGMA table_info(threads)").fetchall()
    return {str(row[1]) for row in rows}


def sync(
    paths: SyncPaths,
    *,
    dry_run: bool,
    target_provider: str | None = None,
    include_zst: bool = True,
    include_unindexed: bool = True,
    allow_external_paths: bool = False,
) -> int:
    if not paths.codex_state_db.exists():
        raise FileNotFoundError(f"找不到 Codex 会话数据库：{paths.codex_state_db}")

    provider = load_provider(paths, explicit_bucket=target_provider)
    zstd_backend = detect_zstd_backend() if include_zst else None

    try:
        con = connect_readonly(paths.codex_state_db) if dry_run else connect_readwrite(paths.codex_state_db)
    except sqlite3.OperationalError as exc:
        raise RuntimeError(
            f"无法打开 Codex 会话数据库（请确认已完全关闭 Codex / ChatGPT）：{exc}"
        ) from exc

    try:
        columns = get_threads_columns(con)
        if not columns or "model_provider" not in columns:
            raise RuntimeError(
                f"数据库 {paths.codex_state_db.name} 缺少 threads.model_provider 列，可能是不支持的 Codex 版本。"
            )

        has_user_event_cols = "has_user_event" in columns and "first_user_message" in columns
        has_rollout_path_col = "rollout_path" in columns

        provider_rows = int(
            con.execute(
                "select count(*) from threads where coalesce(model_provider, '') <> ?",
                (provider.bucket,),
            ).fetchone()[0]
        )
        user_event_rows = 0
        if has_user_event_cols:
            user_event_rows = int(
                con.execute(
                    """
                    select count(*) from threads
                    where coalesce(has_user_event, 0)=0
                      and trim(coalesce(first_user_message, '')) <> ''
                    """
                ).fetchone()[0]
            )

        scan = inspect_rollouts(
            con,
            paths,
            provider.bucket,
            has_rollout_path_col=has_rollout_path_col,
            include_zst=include_zst,
            include_unindexed=include_unindexed,
            allow_external_paths=allow_external_paths,
            zstd_backend=zstd_backend,
        )

        print(f"当前供应商：{provider.name} ({provider.provider_id})")
        print(f"目标数据库：{paths.codex_state_db}")
        print(f"统一目标：model_provider = {provider.bucket}")
        plain_edits = sum(1 for edit in scan.edits if not edit.is_zst)
        zst_edits = sum(1 for edit in scan.edits if edit.is_zst)
        meta_detail = (
            f"{len(scan.edits)} 个（.jsonl {plain_edits}，.zst {zst_edits}）"
            if zst_edits
            else f"{len(scan.edits)} 个"
        )
        print(
            f"待处理：数据库供应商 {provider_rows} 条，会话元数据 {meta_detail}，"
            f"用户消息标记 {user_event_rows} 条"
        )
        if scan.missing:
            print(f"提示：{scan.missing} 个旧会话文件已不存在，数据库记录仍会正常同步。")
        if scan.skipped_zst:
            reason = "已通过 --no-zst 跳过" if not include_zst else "未检测到 zstd 支持，可安装 zstandard 或 zstd CLI"
            print(f"提示：跳过 {scan.skipped_zst} 个 .zst 压缩会话文件（{reason}）。")
        if scan.skipped_external:
            print(f"安全提示：已跳过 {scan.skipped_external} 个位于 Codex 目录之外的会话路径。")
        if scan.skipped_symlinks:
            print(f"安全提示：已跳过 {scan.skipped_symlinks} 个符号链接路径。")
        if scan.unreadable:
            print(f"提示：{scan.unreadable} 个会话文件无法读取，已跳过。")

        if dry_run:
            print("检查完成：未写入任何文件。")
            return 0
        if provider_rows == 0 and user_event_rows == 0 and not scan.edits:
            print("聊天记录已经与当前供应商一致，无需修改。")
            return 0

        backup_database(paths.codex_state_db, paths.backup_db)
        if provider_rows > 0 or user_event_rows > 0:
            try:
                con.execute("begin immediate")
                if provider_rows > 0:
                    con.execute(
                        "update threads set model_provider=? where coalesce(model_provider, '') <> ?",
                        (provider.bucket, provider.bucket),
                    )
                if user_event_rows > 0 and has_user_event_cols:
                    con.execute(
                        """
                        update threads set has_user_event=1
                        where coalesce(has_user_event, 0)=0
                          and trim(coalesce(first_user_message, '')) <> ''
                        """
                    )
                con.commit()
            except sqlite3.OperationalError as exc:
                con.rollback()
                raise RuntimeError(
                    f"写入数据库失败（请确认 Codex 已完全关闭且未被占用）：{exc}"
                ) from exc
            except Exception:
                con.rollback()
                raise
            try:
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
    finally:
        con.close()

    updated_files = 0
    failed_files: list[tuple[Path, Exception]] = []
    for edit in scan.edits:
        try:
            replace_first_line(edit, zstd_backend=zstd_backend)
            updated_files += 1
        except Exception as exc:
            failed_files.append((edit.path, exc))

    if failed_files:
        print(f"部分会话文件更新失败：成功 {updated_files} 个，失败 {len(failed_files)} 个。")
        for path, exc in failed_files[:10]:
            print(f"  - {path.name}: {exc}")
        print(f"滚动备份：{paths.backup_db}")
        return 1

    print("同步完成。")
    print(f"滚动备份：{paths.backup_db}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="手动同步 CC Switch 当前供应商与 Codex 本地聊天记录"
    )
    parser.add_argument("--dry-run", action="store_true", help="只检查，不写入任何文件")
    parser.add_argument(
        "--restore",
        action="store_true",
        help="从滚动备份恢复 Codex 会话数据库（可配合 --dry-run 先校验备份）",
    )
    parser.add_argument(
        "--target-provider",
        metavar="PROVIDER",
        help="手动指定目标 model_provider（如 openai、custom），不依赖 CC Switch",
    )
    parser.add_argument(
        "--cc-switch-dir",
        metavar="DIR",
        help="自定义 CC Switch 配置目录（默认读取 CODEX_HISTORY_CC_SWITCH_DIR 或 ~/.cc-switch）",
    )
    parser.add_argument(
        "--codex-dir",
        metavar="DIR",
        help="自定义 Codex 数据目录（默认读取 CODEX_HISTORY_CODEX_DIR 或 ~/.codex）",
    )
    parser.add_argument(
        "--state-db",
        metavar="FILE",
        help="显式指定 Codex state_*.sqlite 数据库路径（默认自动检测最新版本）",
    )
    parser.add_argument(
        "--no-zst",
        action="store_true",
        help="跳过 .zst 压缩会话文件，仅处理未压缩的 .jsonl 会话文件",
    )
    parser.add_argument(
        "--skip-unindexed",
        action="store_true",
        help="仅处理数据库中记录的会话文件，不额外扫描 sessions/ 与 archived_sessions/ 目录",
    )
    parser.add_argument(
        "--allow-external-paths",
        action="store_true",
        help="允许修改位于 Codex 数据目录之外的 rollout_path（默认出于安全限制跳过）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        paths = resolve_paths(
            cc_switch_dir=args.cc_switch_dir,
            codex_dir=args.codex_dir,
            state_db=args.state_db,
        )
        if args.restore:
            return restore_database(paths, dry_run=args.dry_run)
        return sync(
            paths,
            dry_run=args.dry_run,
            target_provider=args.target_provider,
            include_zst=not args.no_zst,
            include_unindexed=not args.skip_unindexed,
            allow_external_paths=args.allow_external_paths,
        )
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
