"""Comprehensive offline unit tests for wiztree-mcp v2.0."""

from __future__ import annotations

import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

import wiztree_mcp as w
from wiztree_core import cache as core_cache
from wiztree_core import cli as core_cli
from wiztree_core import index as core_index
from wiztree_core import rendering as core_rendering


def _write_csv(path: Path, lines: list[str]) -> str:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return str(path)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        w.reset_exe_cache()
        self.addCleanup(w.reset_exe_cache)

    def test_extract_exe_from_command(self):
        self.assertEqual(
            core_cli._extract_exe_from_command('"D:\\Program Files\\WizTree\\WizTree64.exe" "%1"'),
            Path(r"D:\Program Files\WizTree\WizTree64.exe"),
        )
        self.assertEqual(
            core_cli._extract_exe_from_command(r"D:\WizTree\WizTree64.exe %1"),
            Path(r"D:\WizTree\WizTree64.exe"),
        )

    def test_resolve_via_registry_candidates(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "WizTree64.exe"
            fake.write_bytes(b"MZ")
            with patch.dict(os.environ, {"WIZTREE_EXE": "", "WIZTREE_DIR": "", "ProgramFiles": td, "ProgramFiles(x86)": td, "ProgramW6432": td, "LOCALAPPDATA": td}), \
                    patch.object(core_cli, "_registry_candidates", return_value=iter([fake])), \
                    patch.object(core_cli.shutil, "which", return_value=None), \
                    patch.object(core_cli, "find_running_wiztree_exe", return_value=None):
                self.assertEqual(core_cli.resolve_wiztree_exe(), str(fake))

    def test_resolve_via_path_which(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "WizTree64.exe"
            fake.write_bytes(b"MZ")
            with patch.dict(os.environ, {"WIZTREE_EXE": "", "WIZTREE_DIR": "", "ProgramFiles": td, "ProgramFiles(x86)": td, "ProgramW6432": td, "LOCALAPPDATA": td, "USERPROFILE": td, "ProgramData": td}), \
                    patch.object(core_cli, "_registry_candidates", return_value=iter([])), \
                    patch.object(core_cli.shutil, "which", return_value=str(fake)), \
                    patch.object(core_cli, "find_running_wiztree_exe", return_value=None):
                self.assertEqual(core_cli.resolve_wiztree_exe(), str(fake))


class CsvParsingTests(unittest.TestCase):
    def test_chinese_header_and_extras_and_extensionless(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_csv(
                Path(td) / "zh.csv",
                [
                    "生成由 WizTree 4.35 2026/12/19 10:00:00",
                    "文件名称,大小,分配,修改时间,属性,文件,文件夹,MFTRECNO,MFTPARENTRECNO,LASTACCESSDATE,CREATEDDATE,FOLDERSIZE,FOLDERALLOCATED,DRIVECAPACITY,FREESPACE,USEDSPACE,RESERVEDSPACE",
                    '"C:\\Root\\",300,4096,2026/12/19 10:00:00,16,3,0,5,0,2026/12/19 09:00:00,2026/01/01 00:00:00,300,4096,10000,4000,6000,0',
                    '"C:\\Root\\payload.",100,4096,2026/12/18 10:00:00,32,0,0,6,5,2026/12/18 09:00:00,2026/01/01 00:00:00,100,4096',
                    '"C:\\Root\\a, b.txt",200,0,2026/12/19 10:00:00,32,0,0,7,5,2026/12/19 09:00:00,2026/01/01 00:00:00,200,0',
                    '"C:\\Root\\noext",50,0,2026/12/19 10:00:00,32,0,0,8,5,2026/12/19 09:00:00,2026/01/01 00:00:00,50,0',
                ],
            )
            rows: list[w.Row] = []
            meta = w.read_wiztree_csv(p, rows.append)
            self.assertEqual(meta.rows, 4)
            self.assertIsNotNone(meta.drive)
            self.assertEqual(meta.drive.capacity, 10000)
            self.assertEqual(rows[1].path, r"C:\Root\payload")
            self.assertEqual(rows[2].path, r"C:\Root\a, b.txt")
            self.assertEqual(rows[3].path, r"C:\Root\noext")
            self.assertEqual(rows[1].created, "2026/01/01 00:00:00")
            self.assertEqual(rows[0].own_size, 300)

    def test_quoted_header_and_no_banner_supporter_csv(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_csv(
                Path(td) / "quoted.csv",
                [
                    '"File Name","Size","Allocated","Modified","Attributes","Files","Folders"',
                    '"D:\\Data\\",500,4096,2026/12/19 10:00:00,16,1,0',
                    '"D:\\Data\\file.bin",500,4096,2026/12/19 10:00:00,32,0,0',
                ],
            )
            rows: list[w.Row] = []
            meta = w.read_wiztree_csv(p, rows.append)
            self.assertEqual(meta.rows, 2)
            self.assertEqual(rows[0].path, "D:\\Data\\")

    def test_read_filetypes_csv_localized(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_csv(
                Path(td) / "ft.csv",
                [
                    "生成由 WizTree 4.35 2026/12/19 22:16:37",
                    "扩展名,文件类型,百分比,大小,分配,文件",
                    '".bin","BIN 文件",96.061,100000,102400,2',
                    '"","(无扩展名)",3.939,4096,4096,1',
                ],
            )
            ft = w.read_filetypes_csv(p)
            self.assertEqual(len(ft), 2)
            self.assertEqual(ft[0].extension, ".bin")
            self.assertEqual(ft[0].description, "BIN 文件")
            self.assertEqual(ft[0].files, 2)
            self.assertEqual(ft[1].extension, "(no extension)")

    def test_single_pass_files_only_derives_common_root_and_allocated(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_csv(
                Path(td) / "files_only.csv",
                [
                    "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                    '"C:\\Work\\a\\one.bin",100,4096,2026/12/19 10:00:00,32,0,0',
                    '"C:\\Work\\b\\two.bin",250,8192,2026/12/19 10:00:00,32,0,0',
                ],
            )
            summary = w.summarize_csv_single_pass(p)
            self.assertEqual(summary.derived_root, r"C:\Work")
            self.assertEqual(summary.total_size, 350)
            self.assertEqual(summary.total_allocated, 12288)
            self.assertEqual(summary.total_files, 2)


class QueryAndIndexTests(unittest.TestCase):
    def test_sqlite_parity_name_sort_over_5000_files_and_allocated(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            lines = [
                "Generated by WizTree 4.35",
                "File Name,Size,Allocated,Modified,Attributes,Files,Folders,FOLDERSIZE,FOLDERALLOCATED",
                '"C:\\Root\\",6000000,12000000,2026/12/19 12:00:00,16,5200,2,0,0',
                '"C:\\Root\\alpha\\",1000,8192,2026/12/19 12:00:00,16,1,0,1000,8192',
                '"C:\\Root\\alpha\\aaa_first.txt",1000,8192,2026/12/19 12:00:00,32,0,0,1000,8192',
                '"C:\\Root\\big_sparse\\",100,409600,2026/12/19 12:00:00,16,1,0,100,409600',
                '"C:\\Root\\big_sparse\\sparse.bin",100,409600,2026/12/18 12:00:00,32,0,0,100,409600',
            ]
            # Append 5,200 files after alpha so naive CSV-order[:5000] truncation would miss zzz/aaa edge.
            for i in range(5200):
                lines.append(
                    f'"C:\\Root\\z_{i:05d}.log",{100 + i},4096,2026/12/10 10:00:00,32,0,0,{100 + i},4096'
                )
            csv_path = _write_csv(td_path / "big.csv", lines)

            rec = w.ScanRecord(
                id="big1",
                root=r"C:\Root",
                csv_path=csv_path,
                created_at=1.0,
                duration=0.1,
                csv_bytes=Path(csv_path).stat().st_size,
                rows=5204,
                admin=False,
                signature="{}",
                total_size=6000000,
                total_allocated=12000000,
                total_files=5200,
                total_folders=2,
                owned=True,
            )
            db_path = core_index.ensure_index(rec, td_path, force=True)
            self.assertIsNotNone(db_path)

            # Put a file named "0000_very_first.txt" at the END to prove exact global name sort >5000 rows.
            lines.append('"C:\\Root\\0000_very_first.txt",10,4096,2026/12/10 10:00:00,32,0,0,10,4096')
            csv_path2 = _write_csv(td_path / "big2.csv", lines)
            rec.csv_path = csv_path2
            db_path2 = core_index.ensure_index(rec, td_path, force=True)

            rf = w.RowFilter(kind="file")
            stream_name = w.top_entries(csv_path2, r"C:\Root", rf, 3, "name")
            sql_name = w.top_entries(csv_path2, r"C:\Root", rf, 3, "name", db_path=db_path2)
            self.assertEqual(stream_name.entries[0].name, "0000_very_first.txt")
            self.assertEqual([e.path for e in stream_name.entries], [e.path for e in sql_name.entries])

            # sort_by="files"
            rf_folder = w.RowFilter(kind="folder")
            stream_files = w.top_entries(csv_path2, r"C:\Root", rf_folder, 5, "files")
            sql_files = w.top_entries(csv_path2, r"C:\Root", rf_folder, 5, "files", db_path=db_path2)
            self.assertEqual([e.path for e in stream_files.entries], [e.path for e in sql_files.entries])

            # breakdown with use_allocated=True renders allocated column and accurate share.
            bd_stream = w.breakdown(csv_path2, r"C:\Root\big_sparse", 10, True)
            bd_sql = w.breakdown(csv_path2, r"C:\Root\big_sparse", 10, True, db_path=db_path2)
            self.assertEqual(bd_stream.folder.allocated, 409600)
            self.assertEqual(bd_sql.children[0].allocated, 409600)
            table = core_rendering.render_entries(
                bd_sql.children, bd_sql.folder.allocated, "% of folder", use_allocated=True
            )
            self.assertIn("| Allocated |", table)
            self.assertIn("100.0%", table)
            self.assertNotIn("100 B", table)

            # file_types parity
            ft_stream = w.file_types(csv_path2, r"C:\Root", w.RowFilter(), 10)
            ft_sql = w.file_types(csv_path2, r"C:\Root", w.RowFilter(), 10, db_path=db_path2)
            self.assertEqual(ft_stream[1:], ft_sql[1:])
            self.assertEqual([(a.extension, a.count, a.size) for a in ft_stream[0]], [(a.extension, a.count, a.size) for a in ft_sql[0]])

    def test_diff_scans_reports_growth_shrink_added_removed(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            csv_old = _write_csv(
                td_path / "old.csv",
                [
                    "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                    '"C:\\Proj\\",300,4096,2026/12/18 10:00:00,16,2,1',
                    '"C:\\Proj\\sub\\",200,4096,2026/12/18 10:00:00,16,1,0',
                    '"C:\\Proj\\sub\\keep.bin",200,4096,2026/12/18 10:00:00,32,0,0',
                    '"C:\\Proj\\gone.tmp",100,4096,2026/12/18 10:00:00,32,0,0',
                ],
            )
            csv_new = _write_csv(
                td_path / "new.csv",
                [
                    "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                    '"C:\\Proj\\",500,8192,2026/12/19 10:00:00,16,2,1',
                    '"C:\\Proj\\sub\\",500,8192,2026/12/19 10:00:00,16,2,0',
                    '"C:\\Proj\\sub\\keep.bin",200,4096,2026/12/18 10:00:00,32,0,0',
                    '"C:\\Proj\\sub\\added.bin",300,4096,2026/12/19 10:00:00,32,0,0',
                ],
            )
            old_rec = w.ScanRecord("old", r"C:\Proj", csv_old, 1.0, 0.1, 100, 4, False, "{}", 300, 4096, 2, 1)
            new_rec = w.ScanRecord("new", r"C:\Proj", csv_new, 2.0, 0.1, 100, 4, False, "{}", 500, 8192, 2, 1)
            rep = w.diff_scans(old_rec, new_rec)
            self.assertEqual(rep.net_delta, 200)
            self.assertEqual(rep.grown_folders[0].path, r"C:\Proj\sub")
            self.assertEqual(rep.new_or_grown_files[0].path, r"C:\Proj\sub\added.bin")
            self.assertEqual(rep.removed_files[0].path, r"C:\Proj\gone.tmp")


class DuplicatesTests(unittest.TestCase):
    def test_64k_to_128k_diff_at_byte_70000_not_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            a = td_path / "a.bin"
            b = td_path / "b.bin"
            data_a = bytearray(b"X" * 100_000)
            data_b = bytearray(data_a)
            data_b[70_000] = ord("Y")
            a.write_bytes(data_a)
            b.write_bytes(data_b)

            csv_path = _write_csv(
                td_path / "scan.csv",
                [
                    "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                    f'"{td_path}\\",200000,204800,2026/12/19 10:00:00,16,2,0',
                    f'"{a}",100000,102400,2026/12/19 10:00:00,32,0,0',
                    f'"{b}",100000,102400,2026/12/19 10:00:00,32,0,0',
                ],
            )
            rep_sample = w.find_duplicates(
                csv_path, str(td_path), w.RowFilter(), verify_full=False, max_read_bytes=10_000_000, max_candidates=100
            )
            rep_full = w.find_duplicates(
                csv_path, str(td_path), w.RowFilter(), verify_full=True, max_read_bytes=10_000_000, max_candidates=100
            )
            self.assertEqual(rep_sample.total_groups, 0)
            self.assertEqual(rep_full.total_groups, 0)
            self.assertEqual(rep_sample.bytes_read, 200_000)
            self.assertEqual(rep_sample.hashed, 2)

    def test_ntfs_hardlink_skipped_and_zero_waste(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig = td_path / "orig.bin"
            orig.write_bytes(b"Z" * 50_000)
            link = td_path / "link.bin"
            try:
                os.link(orig, link)
            except OSError:
                self.skipTest("Filesystem does not support hardlinks")

            csv_path = _write_csv(
                td_path / "scan.csv",
                [
                    "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                    f'"{td_path}\\",100000,102400,2026/12/19 10:00:00,16,2,0',
                    f'"{orig}",50000,53248,2026/12/19 10:00:00,32,0,0',
                    f'"{link}",50000,53248,2026/12/19 10:00:00,32,0,0',
                ],
            )
            rep = w.find_duplicates(
                csv_path, str(td_path), w.RowFilter(), verify_full=True, max_read_bytes=10_000_000, max_candidates=100
            )
            self.assertEqual(rep.total_groups, 0)
            self.assertEqual(rep.total_wasted, 0)
            self.assertEqual(rep.hardlinks_skipped, 1)
            self.assertEqual(rep.hashed, 0)

    def test_real_duplicate_hashed_count_not_double_counted(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            payload = b"A" * 300_000
            a = td_path / "one.bin"
            b = td_path / "two.bin"
            a.write_bytes(payload)
            b.write_bytes(payload)
            csv_path = _write_csv(
                td_path / "scan.csv",
                [
                    "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                    f'"{td_path}\\",600000,606208,2026/12/19 10:00:00,16,2,0',
                    f'"{a}",300000,303104,2026/12/19 10:00:00,32,0,0',
                    f'"{b}",300000,303104,2026/12/19 10:00:00,32,0,0',
                ],
            )
            rep = w.find_duplicates(
                csv_path, str(td_path), w.RowFilter(), verify_full=True, max_read_bytes=10_000_000, max_candidates=100
            )
            self.assertEqual(rep.total_groups, 1)
            self.assertTrue(rep.groups[0].verified)
            self.assertEqual(rep.hashed, 2)
            # Sample read 3*64KB per file + full read 300KB per file
            self.assertEqual(rep.bytes_read, 2 * (3 * w.SAMPLE_WINDOW + 300_000))


class CacheSafetyTests(unittest.TestCase):
    def test_timeout_with_partial_csv_rejected_and_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"WIZTREE_MCP_CACHE": td}):
                target_dir = Path(td) / "src"
                target_dir.mkdir()

                def fake_runner(args, timeout, on_tick=None):
                    for a in args:
                        if a.startswith("/export="):
                            Path(a.split("=", 1)[1]).write_text("partial", encoding="utf-8")
                        if a.startswith("/exportfiletypes="):
                            Path(a.split("=", 1)[1]).write_text("partial-ft", encoding="utf-8")
                    return w.RunResult(exit_code=1, duration=1.0, timed_out=True)

                with self.assertRaisesRegex(w.WizTreeError, "aborted after"):
                    core_cache.ensure_scan(str(target_dir), runner=fake_runner)

                self.assertEqual(list(Path(td).glob("scan-*.csv")), [])
                self.assertEqual(list(Path(td).glob("scan-*.filetypes.csv")), [])
                self.assertEqual(core_cache.list_scans(), [])

    def test_admin_true_does_not_reuse_non_admin_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"WIZTREE_MCP_CACHE": td}):
                target_dir = Path(td) / "src"
                target_dir.mkdir()
                calls = 0

                def fake_runner(args, timeout, on_tick=None):
                    nonlocal calls
                    calls += 1
                    for a in args:
                        if a.startswith("/export="):
                            Path(a.split("=", 1)[1]).write_text(
                                f'File Name,Size,Allocated,Modified,Attributes,Files,Folders\n"{target_dir}\\",10,4096,2026/12/19 10:00:00,16,0,0\n',
                                encoding="utf-8",
                            )
                    return w.RunResult(exit_code=0, duration=0.1, timed_out=False)

                r1, reused1 = core_cache.ensure_scan(str(target_dir), admin=False, runner=fake_runner)
                r2, reused2 = core_cache.ensure_scan(str(target_dir), admin=True, runner=fake_runner)
                r3, reused3 = core_cache.ensure_scan(str(target_dir), admin=False, runner=fake_runner)
                self.assertFalse(reused1)
                self.assertFalse(r1.admin)
                self.assertFalse(reused2)
                self.assertTrue(r2.admin)
                self.assertTrue(reused3)
                self.assertTrue(r3.admin)
                self.assertEqual(calls, 2)

    def test_concurrent_registry_updates_and_clear_sidecars(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with patch.dict(os.environ, {"WIZTREE_MCP_CACHE": td, "WIZTREE_MCP_MAX_SCANS": "50"}):
                user_csv = td_path / "user-export.csv"
                user_csv.write_text("dummy", encoding="utf-8")
                png = td_path / "treemap-123.png"
                png.write_bytes(b"PNG")

                def add_one(idx: int):
                    csv_f = td_path / f"scan-{idx}.csv"
                    ft_f = td_path / f"scan-{idx}.filetypes.csv"
                    db_f = td_path / f"scan-{idx}.db"
                    csv_f.write_text("x", encoding="utf-8")
                    ft_f.write_text("x", encoding="utf-8")
                    db_f.write_text("x", encoding="utf-8")
                    core_cache.register_scan(
                        w.ScanRecord(
                            f"id{idx}", r"C:\X", str(csv_f), float(idx), 0.1, 1, 1, False, "{}", 1, 1, 1, 0,
                            owned=True, filetypes_csv=str(ft_f), db_path=str(db_f)
                        )
                    )

                threads = [threading.Thread(target=add_one, args=(i,)) for i in range(10)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                idx_db = td_path / "idx-imp1.db"
                idx_db.write_text("db", encoding="utf-8")
                core_cache.register_scan(
                    w.ScanRecord(
                        "imp1", r"C:\Y", str(user_csv), 999.0, 0.0, 5, 1, False, "{}", 1, 1, 1, 0,
                        owned=False, db_path=str(idx_db)
                    )
                )
                self.assertEqual(len(core_cache.list_scans()), 11)

                core_cache.clear_scans()
                self.assertTrue(user_csv.exists())
                self.assertFalse(idx_db.exists())
                self.assertFalse(png.exists())
                self.assertEqual(list(td_path.glob("scan-*.csv")), [])
                self.assertEqual(list(td_path.glob("scan-*.filetypes.csv")), [])
                self.assertEqual(list(td_path.glob("scan-*.db")), [])


class McpContractTests(unittest.TestCase):
    def test_18_tools_have_annotations_and_tool_error_preserves_message(self):
        async def run():
            tools = await w.server.list_tools()
            self.assertEqual(len(tools), 18)
            by_name = {t.name: t for t in tools}
            for name, tool in by_name.items():
                self.assertIsNotNone(tool.annotations, f"{name} missing ToolAnnotations")
            self.assertTrue(by_name["wiztree_top_files"].annotations.read_only_hint)
            self.assertTrue(by_name["wiztree_clear_cache"].annotations.destructive_hint)

            # Invalid regex must surface ToolError with readable explanation.
            with self.assertRaises(ToolError) as ctx:
                await w.server.call_tool("wiztree_search", {"pattern": "[unclosed", "regex": True})
            self.assertIn("Invalid regular expression", str(ctx.exception))

            # Missing path must surface ToolError with actual error text.
            with self.assertRaises(ToolError) as ctx2:
                await w.server.call_tool("wiztree_top_files", {"path": r"Q:\nope\nowhere"})
            self.assertIn("Path not found", str(ctx2.exception))

            # Export with neither files nor folders must surface ToolError.
            with self.assertRaises(ToolError) as ctx3:
                await w.server.call_tool(
                    "wiztree_export_csv",
                    {"path": "C:\\", "output_path": "out.csv", "include_folders": False, "include_files": False},
                )
            self.assertIn("At least one of include_folders or include_files", str(ctx3.exception))

        asyncio.run(run())


class BackgroundIndexTests(unittest.TestCase):
    def test_background_index_builds_asynchronously_and_updates_registry(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"WIZTREE_MCP_CACHE": td, "WIZTREE_MCP_SQLITE_THRESHOLD": "5"}):
                target_dir = Path(td) / "src"
                target_dir.mkdir()

                def fake_runner(args, timeout, on_tick=None):
                    for a in args:
                        if a.startswith("/export="):
                            lines = [
                                "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                                f'"{target_dir}\\",200,4096,2026/12/19 10:00:00,16,20,0',
                            ]
                            for i in range(20):
                                lines.append(
                                    f'"{target_dir}\\f_{i:02d}.bin",10,4096,2026/12/19 10:00:00,32,0,0'
                                )
                            Path(a.split("=", 1)[1]).write_text("\n".join(lines) + "\n", encoding="utf-8")
                    return w.RunResult(exit_code=0, duration=0.1, timed_out=False)

                rec, reused = core_cache.ensure_scan(str(target_dir), runner=fake_runner)
                self.assertFalse(reused)
                self.assertTrue(core_index.wait_for_index(rec.id, timeout=10.0))

                persisted = core_cache.get_scan(rec.id)
                self.assertIsNotNone(persisted)
                self.assertIsNotNone(persisted.db_path)
                self.assertTrue(Path(persisted.db_path).is_file())
                self.assertEqual(core_cache.attach_ready_index(persisted), persisted.db_path)
                self.assertFalse(core_index.is_indexing(rec.id))
                core_cache.clear_scans()

    def test_attach_ready_index_is_non_blocking_while_building(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with patch.dict(os.environ, {"WIZTREE_MCP_CACHE": td, "WIZTREE_MCP_SQLITE_THRESHOLD": "1"}):
                csv_path = _write_csv(
                    td_path / "scan-block.csv",
                    [
                        "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                        '"C:\\Blk\\",10,4096,2026/12/19 10:00:00,16,1,0',
                        '"C:\\Blk\\a.bin",10,4096,2026/12/19 10:00:00,32,0,0',
                    ],
                )
                rec = w.ScanRecord(
                    "blk1", r"C:\Blk", csv_path, 1.0, 0.1, 100, 2, False, "{}", 10, 4096, 1, 0, owned=True
                )
                core_cache.register_scan(rec)

                entered = threading.Event()
                release = threading.Event()
                real_ensure = core_index.ensure_index

                def slow_ensure(*args, **kwargs):
                    entered.set()
                    release.wait(timeout=5.0)
                    return real_ensure(*args, **kwargs)

                with patch.object(core_index, "ensure_index", side_effect=slow_ensure):
                    self.assertTrue(core_cache.schedule_record_index(rec))
                    self.assertTrue(entered.wait(timeout=5.0))
                    self.assertTrue(core_index.is_indexing(rec.id))

                    # Must return None immediately without blocking on the in-flight job.
                    self.assertIsNone(core_cache.attach_ready_index(rec))

                    # Snapshot line shows indexing status while active.
                    self.assertIn("indexing in background", core_rendering.snapshot_line(rec, rec.root, True))

                    release.set()
                    self.assertTrue(core_index.wait_for_index(rec.id, timeout=10.0))

                ready = core_cache.attach_ready_index(rec)
                self.assertIsNotNone(ready)
                self.assertTrue(Path(ready).is_file())
                self.assertIn(" | indexed", core_rendering.snapshot_line(rec, rec.root, True))
                core_cache.clear_scans()

    def test_clear_scans_cancels_in_flight_background_index_without_deadlock_or_orphans(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with patch.dict(os.environ, {"WIZTREE_MCP_CACHE": td, "WIZTREE_MCP_SQLITE_THRESHOLD": "1"}):
                lines = [
                    "File Name,Size,Allocated,Modified,Attributes,Files,Folders",
                    '"C:\\Big\\",100000,409600,2026/12/19 10:00:00,16,6000,0',
                ]
                for i in range(6000):
                    lines.append(
                        f'"C:\\Big\\f_{i:05d}.bin",10,4096,2026/12/19 10:00:00,32,0,0'
                    )
                csv_path = _write_csv(td_path / "scan-cancel.csv", lines)
                rec = w.ScanRecord(
                    "cncl1", r"C:\Big", csv_path, 1.0, 0.1, 1000, 6001, False, "{}", 100000, 409600, 6000, 0, owned=True
                )
                core_cache.register_scan(rec)

                self.assertTrue(core_cache.schedule_record_index(rec))
                # Immediately clear cache while background thread may be building/committing.
                removed = core_cache.clear_scans()
                self.assertEqual(removed, 1)
                self.assertTrue(core_index.wait_for_index(rec.id, timeout=5.0))
                self.assertEqual(list(td_path.glob("*.db")), [])
                self.assertEqual(list(td_path.glob("*.db.tmp")), [])


if __name__ == "__main__":
    unittest.main()
