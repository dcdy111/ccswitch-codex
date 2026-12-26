"""Unit tests for codex_history_sync."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import codex_history_sync as sync_mod


def _init_cc_switch(cc_dir: Path, providers: list[tuple[str, str, str, str, int]], settings_id: str | None) -> None:
    cc_dir.mkdir(parents=True, exist_ok=True)
    if settings_id is not None:
        (cc_dir / "settings.json").write_text(
            json.dumps({"currentProviderCodex": settings_id}),
            encoding="utf-8",
        )
    db_path = cc_dir / "cc-switch.db"
    with contextlib.closing(sqlite3.connect(str(db_path))) as con:
        con.execute(
            """
            create table providers (
                id text not null,
                app_type text not null,
                name text not null,
                category text,
                settings_config text not null,
                is_current integer not null default 0
            )
            """
        )
        con.executemany(
            "insert into providers (id, app_type, name, category, settings_config, is_current) values (?, 'codex', ?, ?, ?, ?)",
            providers,
        )
        con.commit()


def _init_codex_db(
    db_path: Path,
    rows: list[tuple[str, str, str, int, str]],
    include_user_event_cols: bool = True,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(str(db_path))) as con:
        if include_user_event_cols:
            con.execute(
                """
                create table threads (
                    id text primary key,
                    rollout_path text,
                    model_provider text not null,
                    has_user_event integer not null default 0,
                    first_user_message text not null default ''
                )
                """
            )
            con.executemany(
                "insert into threads (id, rollout_path, model_provider, has_user_event, first_user_message) values (?, ?, ?, ?, ?)",
                rows,
            )
        else:
            con.execute(
                """
                create table threads (
                    id text primary key,
                    rollout_path text,
                    model_provider text not null
                )
                """
            )
            con.executemany(
                "insert into threads (id, rollout_path, model_provider) values (?, ?, ?)",
                [(r[0], r[1], r[2]) for r in rows],
            )
        con.commit()


def _make_rollout(path: Path, model_provider: str, *, bom: bool = False, crlf: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    eol = b"\r\n" if crlf else b"\n"
    line1 = json.dumps(
        {"type": "session_meta", "payload": {"id": "s1", "model_provider": model_provider}},
        separators=(",", ":"),
    ).encode("utf-8")
    line2 = json.dumps({"type": "event_msg", "payload": {"text": "hello"}}).encode("utf-8")
    prefix = b"\xef\xbb\xbf" if bom else b""
    path.write_bytes(prefix + line1 + eol + line2 + eol)


class TestCodexHistorySync(unittest.TestCase):
    def test_parse_top_level_model_provider_ignores_subsections(self) -> None:
        toml_text = """
# comment
model = "gpt-5"

[profiles.work]
model_provider = "wrong_nested"

[model_providers.custom]
name = "custom"
"""
        self.assertIsNone(sync_mod.parse_top_level_model_provider(toml_text))

        toml_with_top = """
# header
model_provider = "relay_one" # inline comment
[profiles.work]
model_provider = "wrong_nested"
"""
        self.assertEqual(sync_mod.parse_top_level_model_provider(toml_with_top), "relay_one")

    def test_infer_bucket_cases(self) -> None:
        self.assertEqual(sync_mod.infer_bucket("codex-official", "", "Anything", "{}"), "openai")
        self.assertEqual(sync_mod.infer_bucket("uuid-1", "official", "My Acct", "{}"), "openai")
        cfg = json.dumps({"config": 'model_provider = "my-relay"\n[profiles.x]\nmodel_provider = "other"\n'})
        self.assertEqual(sync_mod.infer_bucket("uuid-2", "", "Relay", cfg), "my-relay")
        self.assertEqual(sync_mod.infer_bucket("uuid-3", "", "OpenAI Official", "{}"), "openai")
        self.assertEqual(sync_mod.infer_bucket("uuid-4", "", "Custom Relay", "{}"), "custom")

    def test_stale_settings_falls_back_to_db_current_and_handles_special_chars_in_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cc#test space ") as tmp:
            root = Path(tmp)
            cc_dir = root / "cc#switch"
            codex_dir = root / "codex dir"
            _init_cc_switch(
                cc_dir,
                [("p-live", "OpenAI Official", "official", "{}", 1)],
                settings_id="p-deleted",
            )
            paths = sync_mod.resolve_paths(cc_switch_dir=str(cc_dir), codex_dir=str(codex_dir))
            provider = sync_mod.load_provider(paths)
            self.assertEqual(provider.provider_id, "p-live")
            self.assertEqual(provider.bucket, "openai")

    def test_detect_highest_state_db_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_dir = Path(tmp)
            (codex_dir / "state_4.sqlite").write_bytes(b"")
            (codex_dir / "state_5.sqlite").write_bytes(b"")
            (codex_dir / "state_12.sqlite").write_bytes(b"")
            self.assertEqual(sync_mod.detect_state_db(codex_dir).name, "state_12.sqlite")

    def test_sync_dry_run_and_apply_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cc_dir = root / ".cc-switch"
            codex_dir = root / ".codex"
            _init_cc_switch(
                cc_dir,
                [("p-official", "OpenAI Official", "official", "{}", 1)],
                settings_id="p-official",
            )

            r1 = codex_dir / "sessions" / "2026" / "r1.jsonl"
            r2 = codex_dir / "archived_sessions" / "r2.jsonl"
            unindexed = codex_dir / "sessions" / "2026" / "unindexed.jsonl"
            outside = root / "outside.jsonl"
            _make_rollout(r1, "custom", bom=True, crlf=True)
            _make_rollout(r2, "openai")
            _make_rollout(unindexed, "custom")
            _make_rollout(outside, "custom")

            state_db = codex_dir / "state_5.sqlite"
            win_prefixed = "\\\\?\\" + str(r1) if os.name == "nt" else str(r1)
            _init_codex_db(
                state_db,
                [
                    ("t1", str(r1), "custom", 0, "hello"),
                    ("t1-dup", win_prefixed, "custom", 1, "hello"),
                    ("t2", str(r2), "openai", 0, ""),
                    ("t-ext", str(outside), "custom", 1, "outside"),
                    ("t-miss", str(codex_dir / "sessions" / "gone.jsonl"), "custom", 1, "gone"),
                ],
            )

            paths = sync_mod.resolve_paths(cc_switch_dir=str(cc_dir), codex_dir=str(codex_dir))

            # Dry run leaves everything untouched
            rc = sync_mod.sync(paths, dry_run=True)
            self.assertEqual(rc, 0)
            self.assertFalse(paths.backup_db.exists())
            self.assertIn(b'"model_provider":"custom"', r1.read_bytes())

            # Apply sync
            rc = sync_mod.sync(paths, dry_run=False)
            self.assertEqual(rc, 0)
            self.assertTrue(paths.backup_db.exists())

            # DB updated
            with contextlib.closing(sqlite3.connect(str(state_db))) as con:
                providers = {row[0] for row in con.execute("select model_provider from threads")}
                self.assertEqual(providers, {"openai"})
                has_event = con.execute("select has_user_event from threads where id='t1'").fetchone()[0]
                self.assertEqual(has_event, 1)
                empty_event = con.execute("select has_user_event from threads where id='t2'").fetchone()[0]
                self.assertEqual(empty_event, 0)

            # r1 updated preserving BOM & CRLF
            r1_bytes = r1.read_bytes()
            self.assertTrue(r1_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b'"model_provider":"openai"}}\r\n', r1_bytes)
            self.assertIn(b'"text": "hello"', r1_bytes)

            # unindexed updated
            self.assertIn(b'"model_provider":"openai"', unindexed.read_bytes())

            # external file MUST NOT be modified by default (path traversal protection)
            self.assertIn(b'"model_provider":"custom"', outside.read_bytes())

            # Restore recovers original DB and cleans stale WAL/SHM
            Path(str(state_db) + "-wal").write_bytes(b"stale-wal")
            Path(str(state_db) + "-shm").write_bytes(b"stale-shm")
            rc = sync_mod.restore_database(paths, dry_run=False)
            self.assertEqual(rc, 0)
            self.assertFalse(Path(str(state_db) + "-wal").exists())
            self.assertFalse(Path(str(state_db) + "-shm").exists())
            with contextlib.closing(sqlite3.connect(str(state_db))) as con:
                t1_provider = con.execute("select model_provider from threads where id='t1'").fetchone()[0]
                self.assertEqual(t1_provider, "custom")

    def test_zst_rollout_fallback_and_update(self) -> None:
        backend = sync_mod.detect_zstd_backend()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_dir = root / ".codex"
            plain_ref = codex_dir / "archived_sessions" / "old.jsonl"
            zst_file = Path(str(plain_ref) + ".zst")
            zst_file.parent.mkdir(parents=True, exist_ok=True)

            sample = (
                json.dumps(
                    {"type": "session_meta", "payload": {"id": "z1", "model_provider": "custom"}},
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
                + b'{"type":"event_msg","payload":{"text":"kept"}}\n'
            )

            state_db = codex_dir / "state_5.sqlite"
            _init_codex_db(state_db, [("tz", str(plain_ref), "custom", 1, "hi")])
            paths = sync_mod.resolve_paths(codex_dir=str(codex_dir))

            if backend is not None:
                sync_mod.compress_zst_to_file(sample, zst_file, backend)
                rc = sync_mod.sync(paths, dry_run=False, target_provider="openai", include_zst=True)
                self.assertEqual(rc, 0)
                decompressed = sync_mod.decompress_zst_bytes(zst_file, backend)
                lines = decompressed.splitlines()
                self.assertEqual(len(lines), 2)
                self.assertEqual(json.loads(lines[0].decode("utf-8"))["payload"]["model_provider"], "openai")
                self.assertEqual(lines[1], b'{"type":"event_msg","payload":{"text":"kept"}}')
            else:
                zst_file.write_bytes(b"fake-zst")
                rc = sync_mod.sync(paths, dry_run=True, target_provider="openai", include_zst=True)
                self.assertEqual(rc, 0)

    def test_schema_without_has_user_event_and_target_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_dir = Path(tmp) / ".codex"
            state_db = codex_dir / "state_5.sqlite"
            _init_codex_db(
                state_db,
                [("t1", "", "custom", 0, "")],
                include_user_event_cols=False,
            )
            paths = sync_mod.resolve_paths(codex_dir=str(codex_dir))

            with self.assertRaises(ValueError):
                sync_mod.load_provider(paths, explicit_bucket="bad provider;drop")

            rc = sync_mod.sync(paths, dry_run=False, target_provider="openai")
            self.assertEqual(rc, 0)
            with contextlib.closing(sqlite3.connect(str(state_db))) as con:
                val = con.execute("select model_provider from threads where id='t1'").fetchone()[0]
                self.assertEqual(val, "openai")


if __name__ == "__main__":
    unittest.main()
