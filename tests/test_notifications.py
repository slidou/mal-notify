import importlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from notify_common import atomic_save, deliver_embed, publish_state

MODULES = ("mal_notify", "manga_notify")
WEBHOOK = "https://example.invalid/webhook"


def load_module(name):
    with patch.dict(os.environ, {"WEBHOOK_URL": WEBHOOK, "WEBHOOK_MANGA_URL": WEBHOOK}):
        return importlib.import_module(name)


class DeliveryTests(unittest.TestCase):
    def response(self, status, headers=None, value=None, invalid=False):
        result = Mock(status_code=status, headers=headers or {})
        if invalid:
            result.json.side_effect = ValueError("not JSON")
        else:
            result.json.return_value = value or {}
        return result

    def test_rate_limit_non_json_retries_without_crash(self):
        http = Mock()
        http.post.side_effect = [self.response(429, invalid=True), self.response(204)]
        pause = Mock()
        self.assertIs(deliver_embed(http, "fake", {"title":"fixture"}, pause), True)
        pause.assert_called_once_with(2)
        self.assertEqual(http.post.call_count, 2)
        self.assertEqual(http.post.call_args.kwargs["json"]["allowed_mentions"], {"parse":[]})

    def test_long_delay_not_retried(self):
        http = Mock()
        http.post.return_value = self.response(429, {"Retry-After":"120"})
        sleep = Mock()
        self.assertIs(deliver_embed(http,"fake",{},sleep),False)
        sleep.assert_not_called()
        http.post.assert_called_once()

    def test_ambiguous_never_retried(self):
        for result in (RuntimeError("network"), self.response(500), self.response(408), self.response(302)):
            with self.subTest(result=result):
                http=Mock()
                http.post.side_effect=[result]
                self.assertIsNone(deliver_embed(http,"fake",{},Mock()))
                http.post.assert_called_once()

    def test_atomic_save_preserves_previous_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            f=Path(d)/"state.json";f.write_text('{"old":1}')
            with patch("notify_common.os.replace",side_effect=OSError("fixture failure")):
                with self.assertRaises(OSError): atomic_save(f,{"new":2})
            self.assertEqual(f.read_text(),'{"old":1}')
            self.assertEqual(len(list(Path(d).iterdir())),1)
            atomic_save(f,{"new":2})
            self.assertEqual(json.loads(f.read_text()),{"new":2})

class EntryTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"MAL_NOTIFY_STATE_REF": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_error_page_not_approved(self):
        for name in MODULES:
            module=load_module(name)
            with self.subTest(module=name),patch.object(module,"get_page",return_value=("<title>upstream failure</title>no such entry",500)):
                self.assertEqual(module.fetch_entry("90123")[0],"error")

    def test_empty_200_not_approved(self):
        for name in MODULES:
            module=load_module(name)
            with self.subTest(module=name),patch.object(module,"get_page",return_value=("<html></html>",200)):
                self.assertEqual(module.fetch_entry("90123")[0],"error")

    def test_pending_and_approved(self):
        for name in MODULES:
            module=load_module(name)
            with patch.object(module,"get_page",return_value=("<title>Fixture</title>pending approval",200)):
                self.assertEqual(module.fetch_entry("90123")[0],"pending")
            with patch.object(module,"get_page",return_value=("<title>Fixture</title>",200)):
                self.assertEqual(module.fetch_entry("90123")[0],"approved")

    def test_queue_and_uncertain_preserved_across_runs(self):
        for name in MODULES:
            module=load_module(name)
            with self.subTest(module=name),tempfile.TemporaryDirectory() as d:
                state=Path(d)/"state.json"
                state.write_text(json.dumps({"notified":[str(i) for i in range(1,11)],"watch":{},"failures":0,"alerted":False}))
                window=[str(i) for i in range(1,12)]
                with patch.object(module,"STATE_FILE",state),patch.object(module,"scrape_window",return_value=(window,{})),patch.object(module.time,"sleep"),patch.object(module,"fetch_entry",return_value=("approved",{"mal_id":"11","title":"fixture"})),patch.object(module,"announce",return_value=None) as post:
                    module.main();module.main()
                    self.assertEqual(post.call_count,1)
                    self.assertTrue(json.loads(state.read_text())["watch"]["11"]["delivery_uncertain"])

    def test_definite_rejection_remains_eligible(self):
        for name in MODULES:
            module=load_module(name)
            with self.subTest(module=name),tempfile.TemporaryDirectory() as d:
                state=Path(d)/"state.json"
                state.write_text(json.dumps({"notified":[str(i) for i in range(1,11)],"watch":{},"failures":0,"alerted":False}))
                window=[str(i) for i in range(1,12)]
                with patch.object(module,"STATE_FILE",state),patch.object(module,"scrape_window",return_value=(window,{})),patch.object(module.time,"sleep"),patch.object(module,"fetch_entry",return_value=("approved",{"mal_id":"11","title":"fixture"})),patch.object(module,"announce",side_effect=[False,True]) as post:
                    module.main();module.main()
                    self.assertEqual(post.call_count,2)
                    self.assertIn("11",json.loads(state.read_text())["notified"])


class CheckpointTests(unittest.TestCase):
    def test_push_rejection_propagates_with_only_state_path(self):
        ref = "refs/heads/audit"
        git = Mock(side_effect=[
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 1),
            subprocess.CompletedProcess([], 0),
            subprocess.CalledProcessError(1, ["git", "push"]),
        ])
        with patch.dict(os.environ, {"MAL_NOTIFY_STATE_REF": ref}), patch("notify_common.subprocess.run", git):
            with self.assertRaises(subprocess.CalledProcessError):
                publish_state(Path("state_manga.json"))
        args = [call.args[0] for call in git.call_args_list]
        self.assertEqual(args, [
            ["git", "add", "--", "state_manga.json"],
            ["git", "diff", "--cached", "--quiet", "--", "state_manga.json"],
            ["git", "commit", "--only", "-m", "state update", "--", "state_manga.json"],
            ["git", "push", "origin", f"HEAD:{ref}"],
        ])

    def test_remote_checkpoint_survives_runner_loss_and_rejected_push_blocks_post(self):
        for name in MODULES:
            module = load_module(name)
            with self.subTest(module=name), tempfile.TemporaryDirectory() as directory:
                checkout = Path(directory) / "state.json"
                remote_state = json.dumps({
                    "notified": [str(i) for i in range(1, 11)],
                    "watch": {}, "failures": 0, "alerted": False,
                }).encode()
                checkout.write_bytes(remote_state)

                def checkpoint(file):
                    nonlocal remote_state
                    remote_state = file.read_bytes()
                    self.assertIn("11", json.loads(remote_state)["watch"])

                def lose_runner(*args):
                    self.assertTrue(json.loads(remote_state)["watch"]["11"]["delivery_uncertain"])
                    raise RuntimeError("runner lost after delivery")

                approved = ("approved", {"mal_id": "11", "title": "fixture"})
                with (
                    patch.object(module, "STATE_FILE", checkout),
                    patch.object(module, "scrape_window", return_value=([str(i) for i in range(1, 12)], {})),
                    patch.object(module.time, "sleep"),
                    patch.object(module, "fetch_entry", return_value=approved),
                    patch.object(module, "publish_state") as publish,
                    patch.object(module, "announce", side_effect=lose_runner) as post,
                ):
                    publish.side_effect = subprocess.CalledProcessError(1, ["git", "push"])
                    with self.assertRaises(subprocess.CalledProcessError):
                        module.main()
                    post.assert_not_called()

                    checkout.write_bytes(remote_state)
                    publish.side_effect = checkpoint
                    with self.assertRaisesRegex(RuntimeError, "runner lost"):
                        module.main()
                    post.assert_called_once()

                    checkout.write_bytes(remote_state)
                    module.main()
                    post.assert_called_once()


class CompletenessTests(unittest.TestCase):
    def run_fixture(self, name, initial, window, result=True):
        module=load_module(name)
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"state.json"
            path.write_text(json.dumps(initial))
            snapshots=[]
            def checkpoint(file):
                snapshots.append(json.loads(file.read_text()))
            def fetch(mal_id):
                return ("approved", {"mal_id":mal_id,"title":"fixture"})
            with (patch.dict(os.environ, {"MAL_NOTIFY_STATE_REF":""}),
                  patch.object(module,"STATE_FILE",path),
                  patch.object(module,"scrape_window",return_value=(window,{})),
                  patch.object(module.time,"sleep"),
                  patch.object(module,"fetch_entry",side_effect=fetch) as check,
                  patch.object(module,"publish_state",side_effect=checkpoint),
                  patch.object(module,"announce",return_value=result) as post):
                module.main()
                return json.loads(path.read_text()), snapshots, [c.args[0] for c in check.call_args_list], post.call_count

    def test_old_pending_still_notifiable_outside_window(self):
        for name in MODULES:
            with self.subTest(name=name):
                state={"notified":[str(i) for i in range(1,11)],
                       "watch":{"9000":{"since":"2020-01-01T00:00:00+00:00","tries":100}},
                       "failures":0,"alerted":False}
                final, snapshots, checked, sent=self.run_fixture(name,state,state["notified"])
                self.assertEqual(checked,["9000"])
                self.assertEqual(sent,1)
                self.assertIn("9000",final["notified"])
                self.assertNotIn("9000",final["watch"])
                self.assertTrue(snapshots[0]["watch"]["9000"]["delivery_uncertain"])
                self.assertIn("9000", snapshots[-1]["notified"])

    def test_known_ids_not_truncated(self):
        for name in MODULES:
            with self.subTest(name=name):
                ids=[str(i) for i in range(1,2201)]
                final, _, _, sent=self.run_fixture(name,{"notified":ids,"watch":{},"failures":0,"alerted":False},ids[:20])
                self.assertEqual(final["notified"],ids)
                self.assertEqual(sent,0)

    def test_fresh_checkpoint_and_old_queue_fairness(self):
        for name in MODULES:
            with self.subTest(name=name):
                known=[str(i) for i in range(1,11)]
                new=[str(i) for i in range(100,140)]
                state={"notified":known,"watch":{"9000":{"since":"2026-01-01T00:00:00+00:00","tries":40}},"failures":0,"alerted":False}
                final, snapshots, checked, sent=self.run_fixture(name,state,new+known)
                self.assertEqual(checked[0],"9000")
                self.assertEqual(sent,10)
                self.assertTrue(set(new).issubset(snapshots[0]["watch"]))
                self.assertTrue(set(new).issubset(set(final["notified"])|set(final["watch"])))
                self.assertNotIn("9000",final["watch"])


    def test_long_wait_takes_priority_over_fewer_attempts(self):
        for name in MODULES:
            with self.subTest(name=name):
                known = [str(i) for i in range(1, 11)]
                new = [str(i) for i in range(100, 140)]
                old = {
                    str(i): {"since": "2021-01-01T00:00:00+00:00", "tries": 1,
                             "last_checked_at": "2026-12-29T00:00:00+00:00"}
                    for i in range(200, 220)
                }
                old["9000"] = {"since": "2020-01-01T00:00:00+00:00", "tries": 500}
                state = {"notified": known, "watch": old, "failures": 0, "alerted": False}
                final, _, checked, _ = self.run_fixture(name, state, new + known, result=False)
                self.assertEqual(checked[:2], ["9000", new[-1]])
                self.assertEqual(len(checked), 20)
                self.assertEqual(final["watch"]["9000"]["tries"], 501)
                self.assertIn("last_checked_at", final["watch"]["9000"])
