#!/usr/bin/env python3
"""Tests for the collector: node pseudonyms (anonymisation) and aggregates.

The dashboard is meant to be shareable publicly, so the one property that must
never regress is: a real hostname cannot reach a published sample. These tests
run against collector/app.py directly (stdlib only, no sockets):

    python3 tools/test_collector.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "collector"))

import app  # noqa: E402


def sample(node, seq=0, session="s1"):
    """A minimal but valid agent payload."""
    return {
        "node": node,
        "boot_id": "boot-" + node,
        "session": session,
        "seq": seq,
        "gpu": {"util": 50.0, "power_w": 40.0},
        "cpu": {"total": 10.0, "per_core": [10.0] * 4},
        "mem": {"total_kib": 1000.0, "avail_kib": 500.0},
    }


class TestSuffix(unittest.TestCase):
    def test_sequence_has_no_gaps_or_collisions(self):
        labels = [app.pseudonym_suffix(i) for i in range(800)]
        self.assertEqual(labels[:3], ["a", "b", "c"])
        self.assertEqual(labels[25], "z")
        self.assertEqual(labels[26], "aa")
        self.assertEqual(labels[27], "ab")
        self.assertEqual(labels[51], "az")
        self.assertEqual(labels[52], "ba")
        self.assertEqual(len(set(labels)), len(labels))


class TestNaming(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "aliases.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_assigns_alphabetically_in_first_seen_order(self):
        naming = app.Naming()
        self.assertEqual(naming.publish("host-9"), "spark-a")
        self.assertEqual(naming.publish("host-3"), "spark-b")
        self.assertEqual(naming.publish("host-7"), "spark-c")
        # Idempotent: the same real name keeps its label forever.
        self.assertEqual(naming.publish("host-3"), "spark-b")

    def test_never_publishes_the_real_name(self):
        naming = app.Naming()
        real = ["spark-1a2b", "dgx-node-004", "gb10.local"]
        for name in real:
            self.assertNotIn(naming.publish(name), real)

    def test_explicit_pin_wins_and_is_not_reissued(self):
        naming = app.Naming(aliases={"node-2": "spark-a"})
        self.assertEqual(naming.publish("node-2"), "spark-a")
        self.assertEqual(naming.publish("node-1"), "spark-b")
        self.assertEqual(naming.publish("node-3"), "spark-c")

    def test_state_file_makes_labels_survive_a_restart(self):
        first = app.Naming(state_path=self.state)
        self.assertEqual(first.publish("host-a"), "spark-a")
        self.assertEqual(first.publish("host-b"), "spark-b")
        self.assertTrue(os.path.exists(self.state))

        # A restart, with the nodes reconnecting in the opposite order.
        second = app.Naming(state_path=self.state)
        self.assertEqual(second.publish("host-b"), "spark-b")
        self.assertEqual(second.publish("host-a"), "spark-a")
        # A brand new node continues the sequence instead of reusing a letter.
        self.assertEqual(second.publish("host-c"), "spark-c")

    def test_state_file_is_plain_json_and_contains_no_secrets(self):
        naming = app.Naming(state_path=self.state)
        naming.publish("host-a")
        with open(self.state, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data, {"nodes": {"host-a": "spark-a"}})

    def test_corrupt_state_file_is_ignored_not_fatal(self):
        with open(self.state, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        naming = app.Naming(state_path=self.state)
        self.assertEqual(naming.publish("host-a"), "spark-a")

    def test_unwritable_state_file_does_not_break_the_collector(self):
        naming = app.Naming(state_path="/proc/aliases.json")
        self.assertEqual(naming.publish("host-a"), "spark-a")
        self.assertEqual(naming.publish("host-b"), "spark-b")

    def test_prefix_is_configurable(self):
        naming = app.Naming(prefix="node-")
        self.assertEqual(naming.publish("host-a"), "node-a")

    def test_real_name_that_looks_like_a_label_gets_the_next_free_one(self):
        naming = app.Naming()
        self.assertEqual(naming.publish("spark-a"), "spark-a")
        # A second machine must not be handed the same published name.
        self.assertEqual(naming.publish("host-b"), "spark-b")
        self.assertNotEqual(naming.publish("spark-b"), "spark-a")

    def test_obfuscation_can_be_turned_off_for_private_dashboards(self):
        naming = app.Naming(obfuscate=False)
        self.assertEqual(naming.publish("host-a"), "host-a")
        self.assertIn("REAL NAMES", naming.summary())

    def test_summary_reports_mode_and_state(self):
        self.assertIn("pseudonyms", app.Naming().summary())
        self.assertIn(self.state, app.Naming(state_path=self.state).summary())


class TestStorePublishing(unittest.TestCase):
    """The ingest path is where a leak would actually happen."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        state = os.path.join(self.tmp.name, "aliases.json")
        self.store = app.Store(naming=app.Naming(state_path=state))

    def tearDown(self):
        self.tmp.cleanup()

    def test_snapshot_carries_pseudonyms_only(self):
        status, _ = self.store.ingest(sample("secret-host-1"))
        self.assertEqual(status, 200)
        snap = self.store.snapshot(history=True)
        node = snap["nodes"][0]
        self.assertEqual(node["node"], "spark-a")
        raw = json.dumps(snap)
        self.assertNotIn("secret-host-1", raw)
        self.assertNotIn("boot-", raw)
        self.assertNotIn("session", raw)

    def test_panels_come_back_in_pseudonym_order(self):
        for name in ("zeta", "alpha", "mike"):
            self.store.ingest(sample(name))
        names = [n["node"] for n in self.store.snapshot()["nodes"]]
        self.assertEqual(names, ["spark-a", "spark-b", "spark-c"])

    def test_label_is_stable_across_samples(self):
        for seq in range(3):
            self.store.ingest(sample("host-a", seq=seq))
        self.assertEqual(self.store.snapshot()["nodes"][0]["node"], "spark-a")

    def test_allowlist_still_uses_real_names(self):
        store = app.Store(allowed=["good-host"],
                          naming=app.Naming())
        self.assertEqual(store.ingest(sample("bad-host"))[0], 403)
        self.assertEqual(store.ingest(sample("good-host"))[0], 200)
        self.assertEqual(store.snapshot()["nodes"][0]["node"], "spark-a")


class TestAggregates(unittest.TestCase):
    """A valid sample may omit optional fields; aggregates must tolerate it."""

    def setUp(self):
        self.store = app.Store(naming=app.Naming())

    def payload(self, node, gpu=None, seq=0):
        body = sample(node, seq=seq)
        if gpu is None:
            body.pop("gpu")
        else:
            body["gpu"] = gpu
        return body

    def test_gpu_without_power_does_not_break_the_snapshot(self):
        self.store.ingest(self.payload("host-a", {"util": 42.0}))
        cluster = self.store.snapshot()["cluster"]
        self.assertEqual(cluster["gpu_util_avg"], 42.0)
        self.assertIsNone(cluster["power_w_sum"])

    def test_power_sums_only_the_nodes_that_report_it(self):
        self.store.ingest(self.payload("host-a", {"util": 10.0, "power_w": 30.0}))
        self.store.ingest(self.payload("host-b", {"util": 20.0}))
        cluster = self.store.snapshot()["cluster"]
        self.assertEqual(cluster["gpu_util_avg"], 15.0)
        self.assertEqual(cluster["power_w_sum"], 30.0)

    def test_node_without_gpu_is_counted_but_not_averaged(self):
        self.store.ingest(self.payload("host-a", None))
        self.store.ingest(self.payload("host-b", {"util": 80.0, "power_w": 50.0}))
        cluster = self.store.snapshot()["cluster"]
        self.assertEqual(cluster["nodes_total"], 2)
        self.assertEqual(cluster["gpu_util_avg"], 80.0)


class TestDisk(unittest.TestCase):
    """Disk figures must agree with `df`, which is what people compare against.

    ext4 reserves 5% of the filesystem for root: f_bfree counts it, f_bavail
    does not. The old agent sent f_bavail, so `total - free` swallowed the
    reserve (0.93 TB used where df says 0.74 TB).
    """

    TOTAL = 4031871553536
    USED = 815218212864
    AVAIL = 3011812487168

    def payload(self, free, avail=None):
        body = sample("host-a")
        body["disk"] = {"total_bytes": self.TOTAL, "free_bytes": free}
        if avail is not None:
            body["disk"]["avail_bytes"] = avail
        return body

    def disk(self, payload):
        store = app.Store(naming=app.Naming())
        self.assertEqual(store.ingest(payload)[0], 200)
        return store.snapshot()["nodes"][0]["disk"]

    def test_used_matches_df_used(self):
        item = self.disk(self.payload(self.TOTAL - self.USED, self.AVAIL))
        self.assertEqual(item["total_bytes"], self.TOTAL)
        self.assertEqual(item["free_bytes"], self.TOTAL - self.USED)
        self.assertEqual(item["total_bytes"] - item["free_bytes"], self.USED)

    def test_used_pct_matches_df_use_percent(self):
        item = self.disk(self.payload(self.TOTAL - self.USED, self.AVAIL))
        df_pct = 100.0 * self.USED / (self.USED + self.AVAIL)
        self.assertAlmostEqual(item["used_pct"], df_pct, 1)   # 21.3%, not 25.3%
        self.assertAlmostEqual(item["used_pct"], 21.3, 1)

    def test_old_agent_without_avail_falls_back_to_total(self):
        total = self.TOTAL
        avail = int(total * 0.75)          # what the old agent sent as free
        item = self.disk(self.payload(avail))
        self.assertAlmostEqual(item["used_pct"], 25.0, 1)
        self.assertNotIn("avail_bytes", item)

    def test_avail_cannot_exceed_total(self):
        payload = self.payload(self.TOTAL - self.USED, self.TOTAL + 1)
        with self.assertRaises(ValueError):
            app.parse_sample(payload)

    def test_full_disk_reads_as_full_and_never_over_100(self):
        item = self.disk(self.payload(0, 0))
        self.assertEqual(item["used_pct"], 100.0)


class TestTemperatures(unittest.TestCase):
    """All-time GPU and SoC extrema, plus the series the chart plots."""

    def setUp(self):
        # min_interval=0: these tests push samples back to back.
        self.store = app.Store(naming=app.Naming(), min_interval=0)

    def send(self, gpu_c=None, soc_c=None, seq=0, session="s1"):
        body = sample("host-a", seq=seq, session=session)
        body["gpu"]["util"] = 50.0
        if gpu_c is not None:
            body["gpu"]["temp_c"] = gpu_c
        if soc_c is not None:
            body["temp_c"] = soc_c
        self.assertEqual(self.store.ingest(body)[0], 200)

    def node(self, history=False):
        return self.store.snapshot(history=history)["nodes"][0]

    def test_min_and_max_track_every_sample(self):
        for seq, (g, s) in enumerate([(60, 55), (45, 70), (80, 50)]):
            self.send(g, s, seq=seq)
        temps = self.node()["temps"]
        self.assertEqual(temps["gpu"], {"min": 45.0, "max": 80.0})
        self.assertEqual(temps["soc"], {"min": 50.0, "max": 70.0})

    def test_extrema_are_not_reset_by_a_new_agent_session(self):
        self.send(70, 60, seq=0)
        # Reboot: new session, seq back to 0, cooler readings.
        self.send(40, 45, seq=0, session="s2")
        temps = self.node()["temps"]
        self.assertEqual(temps["gpu"], {"min": 40.0, "max": 70.0})
        self.assertEqual(temps["soc"], {"min": 45.0, "max": 60.0})

    def test_missing_readings_do_not_reset_or_zero_the_extrema(self):
        self.send(65, 58, seq=0)
        self.send(None, 60, seq=1)          # GPU sensor silent this tick
        temps = self.node()["temps"]
        self.assertEqual(temps["gpu"], {"min": 65.0, "max": 65.0})
        self.assertEqual(temps["soc"], {"min": 58.0, "max": 60.0})

    def test_node_without_temperature_reports_no_temps_block(self):
        self.store.ingest(sample("host-a"))
        self.assertNotIn("temps", self.node())

    def test_history_carries_both_series_for_the_chart(self):
        self.send(60, 55, seq=0)
        self.send(66, 57, seq=1)
        hist = self.node(history=True)["history"]
        self.assertEqual(hist["gpu_temp"], [60.0, 66.0])
        self.assertEqual(hist["soc_temp"], [55.0, 57.0])

    def test_history_series_tolerate_missing_samples(self):
        self.send(60, 55, seq=0)
        self.send(None, None, seq=1)
        self.send(62, 56, seq=2)
        hist = self.node(history=True)["history"]
        self.assertEqual(hist["gpu_temp"], [60.0, 62.0])
        self.assertEqual(hist["soc_temp"], [55.0, 56.0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
