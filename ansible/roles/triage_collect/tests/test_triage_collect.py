"""triage-collect: what one request may read. No journalctl/systemctl: the
reader is replaced, pm2 logs are real files in a temp dir.

Run: python3 -m unittest discover -s ansible/roles/triage_collect/tests -v"""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "files", "triage-collect.py")
loader = importlib.machinery.SourceFileLoader("triage_collect", FILE)
spec = importlib.util.spec_from_loader("triage_collect", loader)
tc = importlib.util.module_from_spec(spec)
loader.exec_module(tc)

CFG = {"pm2_apps": ["glucose", "glucose-libre", "clear-transcript-bot", "market-data-collector"],
       "kernel_alarms": ["oom_kill_notify"],
       "alarms": {"market_data_stale": {"pm2": ["market-data-collector"], "units": ["s3-mirror.service"]}}}


class Plan(unittest.TestCase):
    def test_request_must_be_two_plain_tokens(self):
        for bad in ("", "oom_kill_notify", "a b c", "x; reboot", "x $(id)", "a\tb\nc", "a " + "b" * 200):
            self.assertIn("error", tc.collect(bad, CFG, reader=self.fail))

    def test_unknown_alarm_reads_nothing(self):
        self.assertEqual(tc.collect("link_latency ping.x", CFG, reader=self.fail), {"sources": {}, "errors": {}})

    def test_pm2_chart_picks_the_longest_allowlisted_app(self):
        self.assertEqual(tc.plan("pm2_app_down", "app.pm2_glucose-libre_processes", CFG),
                         [("pm2:glucose-libre", "pm2", "glucose-libre")])

    def test_logs_never_apps_get_state_only_by_chart_and_by_mapping(self):
        cfg = {**CFG, "pm2_logs_never": ["glucose-*"],
               "alarms": {"glucose_data_stale": {"pm2": ["glucose-publisher", "market-data-collector"]}}}
        self.assertEqual(tc.plan("pm2_app_down", "app.pm2_glucose-libre_processes", cfg),
                         [("pm2:glucose-libre:state", "pm2_state", "glucose-libre")])
        self.assertEqual([k for _, k, _ in tc.plan("glucose_data_stale", "filecheck_glucose.x", cfg)],
                         ["pm2_state", "pm2"])

    def test_state_only_units_never_read_the_journal(self):
        cfg = {"alarms": {"edalle_foodops_prod_down": {"units_state": ["edalle@prod.service"]}}}
        self.assertEqual(tc.plan("edalle_foodops_prod_down", "httpcheck_x.y", cfg),
                         [("unit:edalle@prod.service:state", "unit_state", "edalle@prod.service")])

    def test_pm2_app_not_in_allowlist_is_not_read(self):
        self.assertEqual(tc.plan("pm2_app_down", "app.pm2_other-bot_processes", CFG), [])

    def test_mapped_alarm_reads_its_apps_and_units(self):
        kinds = [k for _, k, _ in tc.plan("market_data_stale", "filecheck_market.x", CFG)]
        self.assertEqual(kinds, ["pm2", "unit_state", "unit_journal"])

    def test_reader_failure_is_reported_per_source(self):
        def reader(kind, arg, cfg):
            raise OSError("exit 1: denied")
        out = tc.collect("oom_kill_notify mem.oom_kill", CFG, reader=reader)
        self.assertEqual(out, {"sources": {}, "errors": {"kernel": "exit 1: denied"}})

    def test_total_size_is_capped(self):
        big = "x" * (tc.TOTAL_BYTES - 10)
        out = tc.collect("market_data_stale c", CFG, reader=lambda kind, arg, cfg: big)
        self.assertLessEqual(sum(map(len, out["sources"].values())), tc.TOTAL_BYTES)
        self.assertIn("skipped: total size cap", out["errors"].values())


class Pm2Logs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, text):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def test_current_logs_only_error_first(self):
        self.put("glucose-libre-out.log", "ok\n")
        self.put("glucose-libre-error.log", "boom\n")
        self.put("glucose-libre-error__2026-12-01_00-00-00.log", "old\n")
        self.put("glucose-error.log", "other app\n")
        logs = tc.pm2_logs("glucose-libre", self.dir)
        self.assertEqual(list(logs), ["glucose-libre-error", "glucose-libre-out"])
        self.assertEqual(logs["glucose-libre-error"], "boom")

    def test_cluster_instances_and_source_names(self):
        self.put("patterns-journal-error-12.log", "e\n")
        out = tc.collect("pm2_app_down app.pm2_patterns-journal_processes",
                         {"pm2_apps": ["patterns-journal"], "pm2_log_dir": self.dir})
        self.assertEqual(out["sources"], {"pm2:patterns-journal:error-12": "e"})

    def test_tail_keeps_last_lines_and_drops_the_cut_one(self):
        self.put("a-out.log", "".join(f"line {i}\n" for i in range(20000)))
        text = tc.pm2_logs("a", self.dir)["a-out"]
        lines = text.splitlines()
        self.assertEqual(len(lines), tc.LINES)
        self.assertEqual(lines[-1], "line 19999")

    def test_symlink_and_fifo_refused(self):
        os.symlink("/etc/hostname", os.path.join(self.dir, "a-out.log"))
        os.mkfifo(os.path.join(self.dir, "b-out.log"))
        for app in ("a", "b"):
            with self.assertRaises(OSError):
                tc.pm2_logs(app, self.dir)

    def test_no_logs_is_an_error(self):
        with self.assertRaises(OSError):
            tc.pm2_logs("missing", self.dir)

    def test_state_reports_liveness_without_any_log_content(self):
        self.put("glucose-libre-out.log", "high glucose 10,8 mmol/L\n")
        pids, proc = os.path.join(self.dir, "pids"), os.path.join(self.dir, "proc")
        os.makedirs(os.path.join(proc, "4242"))
        os.mkdir(pids)
        with open(os.path.join(proc, "uptime"), "w") as f:
            f.write("1000.00 1.00\n")
        ticks = os.sysconf("SC_CLK_TCK")
        with open(os.path.join(proc, "4242", "stat"), "w") as f:
            f.write("4242 (py thon) S " + " ".join(["0"] * 18) + f" {400 * ticks} 0\n")
        with open(os.path.join(pids, "glucose-libre-24.pid"), "w") as f:
            f.write("4242")
        with open(os.path.join(pids, "glucose-libre-25.pid"), "w") as f:
            f.write("999999")
        cfg = {"pm2_apps": ["glucose-libre"], "pm2_logs_never": ["glucose-*"], "pm2_pid_dir": pids,
               "pm2_log_dir": self.dir}
        with mock.patch.object(tc, "PROC", proc):
            out = tc.collect("pm2_app_down app.pm2_glucose-libre_processes", cfg)
        self.assertEqual(out["sources"], {"pm2:glucose-libre:state": "pm2 id 24: pid 4242 running, state S, uptime 600s\n"
                                                                     "pm2 id 25: pid 999999 not running"})
        self.assertNotIn("mmol", json.dumps(out))


if __name__ == "__main__":
    unittest.main()
