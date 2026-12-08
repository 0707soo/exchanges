import json
import subprocess
import textwrap
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.keeper_recovery import confirmed_jobless_runs, stale_jobless_runs


class KeeperRecoveryTests(unittest.TestCase):
    now = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)

    def stamp(self, minutes):
        return (self.now - timedelta(minutes=minutes)).isoformat()

    def status(self, minutes):
        return {"window_ended_at_utc": self.stamp(minutes)}

    def run_info(self, state, minutes, run_id=1):
        return {"status": state, "createdAt": self.stamp(minutes), "databaseId": run_id}

    def test_old_jobless_queue_is_confirmed_twice(self):
        first = (self.status(120), [self.run_info("queued", 600)], self.now)
        jobs = Mock(return_value=0)
        self.assertEqual(confirmed_jobless_runs(first, lambda: first, 1800, jobs), (1,))
        self.assertEqual([call.args for call in jobs.call_args_list], [(1,), (1,)])

    def test_fresh_status_never_recovers_old_queue(self):
        jobs = Mock(return_value=0)
        runs = [self.run_info("queued", 600)]
        self.assertEqual(stale_jobless_runs(self.status(2), runs, self.now, 1800, jobs), ())
        jobs.assert_not_called()

    def test_running_and_other_unfinished_states_are_protected(self):
        for state, age in [("in_progress", 90), ("pending", 90), ("waiting", 90),
                           ("requested", 90), ("unrecognized", 90), ("queued", 3)]:
            with self.subTest(state=state):
                jobs = Mock(return_value=0)
                runs = [self.run_info("queued", 600), self.run_info(state, age, 2)]
                self.assertEqual(stale_jobless_runs(self.status(120), runs, self.now, 1800, jobs), ())
                jobs.assert_not_called()

    def test_old_queue_with_jobs_or_uncertain_job_count_stays_protected(self):
        for count in [1, None, False, "0"]:
            with self.subTest(count=count):
                runs = [self.run_info("queued", 600)]
                self.assertEqual(stale_jobless_runs(self.status(120), runs, self.now, 1800,
                                                    lambda _: count), ())

    def test_recent_completed_run_cools_down_recovery(self):
        jobs = Mock(return_value=0)
        runs = [self.run_info("completed", 5, 2), self.run_info("queued", 600)]
        self.assertEqual(stale_jobless_runs(self.status(120), runs, self.now, 1800, jobs), ())
        jobs.assert_not_called()

    def test_unknown_timestamps_fail_closed(self):
        jobs = Mock(return_value=0)
        run = self.run_info("queued", 600)
        for stamp in [None, "garbage", "2026-12-08T00:10:00", self.stamp(-1)]:
            with self.subTest(stamp=stamp):
                self.assertEqual(stale_jobless_runs(
                    {"window_ended_at_utc": stamp}, [run], self.now, 1800, jobs,
                ), ())
                self.assertEqual(stale_jobless_runs(
                    self.status(120), [dict(run, createdAt=stamp)], self.now, 1800, jobs,
                ), ())
        jobs.assert_not_called()

    def test_second_pass_blocks_recovery_on_changes(self):
        runs = [self.run_info("queued", 600)]
        first = (self.status(120), runs, self.now)
        for second_status, second_runs in [
            (self.status(1), runs),
            (self.status(100), runs),
            (self.status(120), [self.run_info("in_progress", 600)]),
            (self.status(120), [self.run_info("queued", 500, 2)]),
        ]:
            with self.subTest(second_status=second_status, second_runs=second_runs):
                second = (second_status, second_runs, self.now)
                self.assertEqual(confirmed_jobless_runs(first, lambda: second, 1800,
                                                        lambda _: 0), ())
        self.assertEqual(confirmed_jobless_runs(first, lambda: first, 1800,
                                                Mock(side_effect=[0, 1])), ())

    def test_api_error_aborts_recheck_without_a_decision(self):
        first = (self.status(120), [self.run_info("queued", 600)], self.now)
        jobs = Mock(side_effect=[0, subprocess.CalledProcessError(1, "gh")])
        with self.assertRaises(subprocess.CalledProcessError):
            confirmed_jobless_runs(first, lambda: first, 1800, jobs)


class KeeperWorkflowTests(unittest.TestCase):
    def test_recovery_dispatch_attempt_is_not_repeated_or_cancelled(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/chain-keeper.yml"
        body = textwrap.dedent(path.read_text().split("python - <<'PY'\n", 1)[1].rsplit("          PY", 1)[0])
        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(hours=4)).isoformat()
        replies = {
            "run": [{"status": "queued", "createdAt": old_time, "databaseId": 1234}],
            "api": {"jobs": [], "total_count": 0},
        }

        def command(args, **_kwargs):
            if args[:3] == ["gh", "workflow", "run"]:
                raise subprocess.TimeoutExpired(args, 30)
            self.assertEqual(args[0], "git")
            return subprocess.CompletedProcess(args, 0, "", "")

        with (
            patch.dict("os.environ", {"MONITOR_MINUTES": "1", "STALE_LIMIT_SECONDS": "1800",
                                      "CONTINUE_KEEPER": "false"}),
            patch.object(Path, "exists", return_value=True),
            patch.object(Path, "read_text", return_value=json.dumps({"window_ended_at_utc": old_time})),
            patch("time.time", side_effect=[0, 1, 2, 61]),
            patch("time.sleep"),
            patch("builtins.print") as log,
            patch("subprocess.run", side_effect=command) as run,
            patch("subprocess.check_output", side_effect=lambda args, **_: json.dumps(replies[args[1]]))
            as inspect_runs,
        ):
            exec(compile(body, str(path), "exec"), {})

        gh_calls = [call.args[0] for call in run.call_args_list if call.args[0][0] == "gh"]
        self.assertEqual(len(gh_calls), 1)
        self.assertEqual(gh_calls[0][:4], ["gh", "workflow", "run", "rates-burst-sync.yml"])
        job_queries = [call for call in inspect_runs.call_args_list if call.args[0][1] == "api"]
        self.assertEqual(len(job_queries), 2)
        actions = [json.loads(call.args[0]) for call in log.call_args_list]
        self.assertIn("wait-after-lookup-error", [entry["action"] for entry in actions])
        self.assertIn("wait-active", [entry["action"] for entry in actions])


if __name__ == "__main__":
    unittest.main()
