import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from logsentinel import logscan, paths, remote

ROOT = r"C:\AMPDatastore\Instances"


class Paths(unittest.TestCase):
    def test_the_three_kinds_of_file(self):
        self.assertEqual(
            paths.report_path(ROOT, "Apex01", "crash-2026-12-15_09.26.51-server.txt"),
            ROOT + r"\Apex01\Minecraft\crash-reports\crash-2026-12-15_09.26.51-server.txt",
        )
        self.assertEqual(paths.latest_path(ROOT, "Apex01"), ROOT + r"\Apex01\Minecraft\logs\latest.log")
        self.assertEqual(
            paths.rotated_path(ROOT, "Apex01", "2026-12-15-1.log.gz"),
            ROOT + r"\Apex01\Minecraft\logs\2026-12-15-1.log.gz",
        )

    def test_names_that_try_to_leave_the_allowed_files_are_refused(self):
        bad_reports = [
            "..\\server.properties", "../server.properties", "server.properties", "crash-x.txt",
            "crash-2026-12-15_09.26.51-server.txt & del x", "crash-2026-12-15_09.26.51-server.txt\\..\\..\\ops.json",
            "crash-2026-12-15_09.26.51-server.log", "", "crash-2026-12-15_09.26.51-ser ver.txt",
            'crash-2026-12-15_09.26.51-server.txt"',
        ]
        for name in bad_reports:
            with self.assertRaises(ValueError, msg=name):
                paths.report_path(ROOT, "Apex01", name)
        for name in ("latest.log", "..\\..\\usercache.json", "2026-12-15-1.log", "2026-12-15-1.log.gz & x",
                     "ops.json", "2026-12-15-1.log.gz\\..\\..\\server.properties"):
            with self.assertRaises(ValueError, msg=name):
                paths.rotated_path(ROOT, "Apex01", name)
        for instance in ("..", "Apex01\\..\\..", "Apex 01", "", "Apex01&calc", "%I", "A/B", 'A"B', ".hidden"):
            with self.assertRaises(ValueError, msg=instance):
                paths.latest_path(ROOT, instance)

    def test_root_and_host_are_checked(self):
        for root in ("", "C:", "C:\\a b", "C:\\a\\..\\b", "\\\\server\\share", 'C:\\a"', "C:\\a & b", "/etc"):
            with self.assertRaises(ValueError, msg=root):
                paths.check_root(root)
        self.assertEqual(paths.check_root(ROOT + "\\"), ROOT)
        for host in ("", "-oProxyCommand=calc", "a b", "host;x", "user@host"):
            with self.assertRaises(ValueError, msg=host):
                paths.check_host(host)
        self.assertEqual(paths.check_host("amp-laptop"), "amp-laptop")

    def test_scp_source(self):
        self.assertEqual(
            paths.scp_source("amp-laptop", paths.latest_path(ROOT, "Apex01")),
            "amp-laptop:/C:/AMPDatastore/Instances/Apex01/Minecraft/logs/latest.log",
        )
        with self.assertRaises(ValueError):
            paths.scp_source("amp-laptop", r"C:\x\..\y")

    def test_rotated_logs_sort_by_date_then_number(self):
        names = ["2026-12-15-10.log.gz", "2026-12-15-2.log.gz", "2026-12-16-1.log.gz", "2026-12-15-1.log.gz"]
        self.assertEqual(
            sorted(names, key=paths.rotated_key),
            ["2026-12-15-1.log.gz", "2026-12-15-2.log.gz", "2026-12-15-10.log.gz", "2026-12-16-1.log.gz"],
        )
        self.assertEqual(paths.rotated_key("latest.log"), ("", 0))
        self.assertEqual(paths.rotated_date("2026-12-15-10.log.gz").isoformat(), "2026-12-15")
        self.assertIsNone(paths.rotated_date("2026-13-45-1.log.gz"))


class FakeRun:
    """Stands in for subprocess.run and records every command line."""

    def __init__(self, stdout=b"", returncode=0, stderr=b"", copy=None):
        self.calls = []
        self.stdout, self.returncode, self.stderr, self.copy = stdout, returncode, stderr, copy

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if self.copy is not None and Path(argv[0]).name.lower().startswith("scp"):
            dest = Path(argv[-1])
            name = argv[-2].rsplit("/", 1)[-1]
            (dest / name).write_bytes(self.copy)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


SNAPSHOT = "\r\n".join([
    "#I Apex01 ",
    "R 141182 crash-2026-11-02_14.44.24-server.txt",
    "R 135234 crash-2026-12-15_09.26.51-server.txt",
    "L 13501 latest.log",
    "G 4062 2026-12-15-1.log.gz",
    "G 911 2026-12-15-2.log.gz",
    "#I ADS01 ",
    "#I Bad Name ",
    "R 5 crash-2026-12-15_09.26.51-server.txt",
    "#I BMC401 ",
    "L 1246257 latest.log",
    "R 12 ..\\server.properties",
    "R x crash-2026-06-06_15.59.41-fml.txt",
    "G 10 notalog.gz",
    "something unexpected",
    "",
])


class Ssh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def make(self, **kwargs):
        run = FakeRun(**kwargs)
        return remote.SshRemote("amp-laptop", ROOT, self.tmp.name, run=run), run

    def test_snapshot_parsing_ignores_anything_odd(self):
        r, run = self.make(stdout=SNAPSHOT.encode())
        snap = r.snapshot()
        self.assertEqual(sorted(snap), ["ADS01", "Apex01", "BMC401"])
        apex = snap["Apex01"]
        self.assertEqual(apex.reports, {"crash-2026-11-02_14.44.24-server.txt": 141182,
                                        "crash-2026-12-15_09.26.51-server.txt": 135234})
        self.assertEqual(apex.latest_size, 13501)
        self.assertEqual(apex.rotated_sorted(), ["2026-12-15-1.log.gz", "2026-12-15-2.log.gz"])
        self.assertEqual((snap["BMC401"].reports, snap["BMC401"].latest_size, snap["BMC401"].rotated),
                         ({}, 1246257, {}))
        self.assertEqual(snap["ADS01"].latest_size, None)

    def test_an_answer_that_is_not_a_listing_is_an_error(self):
        for stdout in (b"", b"Access denied\r\n", b"'for' is not recognized"):
            r, _ = self.make(stdout=stdout)
            with self.assertRaises(remote.RemoteError):
                r.snapshot()

    def test_ssh_failure_and_timeout(self):
        r, _ = self.make(returncode=255, stderr=b"ssh: connect to host 192.168.1.175 port 22: Connection timed out")
        with self.assertRaises(remote.RemoteError) as caught:
            r.snapshot()
        self.assertIn("Connection timed out", str(caught.exception))

        def slow(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 40)

        with self.assertRaises(remote.RemoteError):
            remote.SshRemote("amp-laptop", ROOT, self.tmp.name, run=slow).snapshot()

    def test_findstr_with_no_match_is_an_empty_answer(self):
        r, run = self.make(returncode=1)
        self.assertEqual(r.grep_latest("Apex01"), "")
        r, run = self.make(returncode=2, stderr=b"FINDSTR: Cannot open latest.log")
        with self.assertRaises(remote.RemoteError):
            r.grep_latest("Apex01")

    def test_remote_commands_only_list_and_search(self):
        r, run = self.make(stdout=SNAPSHOT.encode())
        r.snapshot()
        r.grep_latest("Apex01")
        commands = [argv[-1] for argv in run.calls]
        self.assertEqual(len(commands), 2)
        self.assertTrue(commands[0].startswith("for /d %I in ("))
        self.assertTrue(commands[1].startswith("findstr /n /l "))
        for pattern in logscan.REMOTE_PATTERNS:
            self.assertIn(f'/c:"{pattern}"', commands[1])
        forbidden = re.compile(
            r"(?i)(?<![a-z])(del|erase|rd|rmdir|move|ren|rename|copy|xcopy|robocopy|mkdir|md|attrib|icacls|"
            r"takeown|taskkill|shutdown|net|sc|reg|wmic|powershell|pwsh|cmd|start|call|type|more|curl|"
            r"certutil|bitsadmin|schtasks|java|set|setx|mklink|format|cipher)(?![a-z])"
        )
        for command in commands:
            # Take the quoted search patterns and paths out, then look at the verbs that are left.
            bare = re.sub(r'"[^"]*"', '""', command)
            self.assertIsNone(forbidden.search(bare), bare)
            self.assertNotIn(">", command)   # no redirection, so nothing can be written
            self.assertNotIn("|", command)
            self.assertNotIn("&&", command)
            for word in re.findall(r"[A-Za-z]{2,}", bare):
                self.assertIn(word.lower(), {"for", "in", "do", "echo", "findstr", "nxi", "zf", "nxf"}, command)
        for argv in run.calls:
            self.assertEqual(argv[-2], "amp-laptop")
            self.assertIn("BatchMode=yes", argv)

    def test_files_are_only_ever_copied_from_the_laptop(self):
        r, run = self.make(copy=b"---- Minecraft Crash Report ----\n")
        text = r.read_report("Apex01", "crash-2026-12-15_09.26.51-server.txt")
        self.assertTrue(text.startswith("---- Minecraft Crash Report"))
        argv = run.calls[0]
        self.assertTrue(Path(argv[0]).name.lower().startswith("scp"))
        self.assertEqual(
            argv[-2],
            "amp-laptop:/C:/AMPDatastore/Instances/Apex01/Minecraft/crash-reports/crash-2026-12-15_09.26.51-server.txt",
        )
        self.assertNotIn("amp-laptop:", argv[-1])          # the destination is local
        self.assertTrue(Path(argv[-1]).parent.samefile(self.tmp.name))
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])  # and cleaned up afterwards
        with self.assertRaises(ValueError):
            r.read_report("Apex01", "..\\server.properties")
        self.assertEqual(len(run.calls), 1)  # the bad name never reached scp

    def test_logs_are_read_line_by_line_and_removed(self):
        import gzip
        r, run = self.make(copy=gzip.compress(b"[10:00:00] [Server thread/INFO]: one\r\n[10:00:01] [Server thread/INFO]: two\n"))
        with r.open_rotated("Apex01", "2026-12-15-1.log.gz") as lines:
            self.assertEqual(list(lines), ["[10:00:00] [Server thread/INFO]: one", "[10:00:01] [Server thread/INFO]: two"])
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])
        r, run = self.make(copy=b"plain line\n")
        with r.open_latest("Apex01") as lines:
            self.assertEqual(list(lines), ["plain line"])
        self.assertTrue(run.calls[0][-2].endswith("/Minecraft/logs/latest.log"))

    def test_missing_file(self):
        r, _ = self.make(returncode=1, stderr=b"scp: No such file or directory")
        with self.assertRaises(remote.RemoteError):
            r.read_report("Apex01", "crash-2026-12-15_09.26.51-server.txt")
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])


class LocalDir(unittest.TestCase):
    def test_same_answers_as_the_laptop_would_give(self):
        with tempfile.TemporaryDirectory() as tmp:
            mc = Path(tmp) / "Apex01" / "Minecraft"
            (mc / "logs").mkdir(parents=True)
            (mc / "crash-reports").mkdir()
            (mc / "crash-reports" / "crash-2026-12-15_09.26.51-server.txt").write_text("x")
            (mc / "crash-reports" / "notes.txt").write_text("x")
            (mc / "logs" / "latest.log").write_text(
                '[09:00:00] [Server thread/INFO]: Done (1.0s)! For help, type "help"\n[09:00:01] [Server thread/INFO]: hi\n'
            )
            (Path(tmp) / "not an instance").mkdir()
            local = remote.LocalDirRemote(tmp)
            snap = local.snapshot()
            self.assertEqual(list(snap), ["Apex01"])
            self.assertEqual(list(snap["Apex01"].reports), ["crash-2026-12-15_09.26.51-server.txt"])
            sigs = logscan.parse_findstr(local.grep_latest("Apex01"))
            self.assertEqual([(s.kind, s.lineno) for s in sigs], [("started", 1)])
            local.fail = "off"
            with self.assertRaises(remote.RemoteError):
                local.snapshot()


if __name__ == "__main__":
    unittest.main()
