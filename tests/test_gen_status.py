import importlib.util
import importlib.machinery
import io
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "gen_status", pathlib.Path(__file__).resolve().parents[1] / "gen-status.py"
)
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)
loader = importlib.machinery.SourceFileLoader(
    "rrd", str(pathlib.Path(__file__).resolve().parents[1] / "k8s-rrd-collect")
)
rrd = importlib.util.module_from_spec(importlib.util.spec_from_loader("rrd", loader))
loader.exec_module(rrd)


class WorkerTests(unittest.TestCase):
    def test_inventory_uses_dedicated_identity_on_controllers_too(self):
        for private in (True, False):
            with patch.object(gen, "INVENTORY_ONLY", private), patch.object(gen.subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = "{}"
                gen.kc_json("get", "nodes")
                gen.kc_text("version")
                prefix = [gen.KUBECTL] + (["--pve-inventory"] if private else [])
                self.assertEqual([call.args[0] for call in run.call_args_list],
                                 [prefix + ["get", "nodes"], prefix + ["version"]])

    @staticmethod
    def node(name, addr, ready="True"):
        return {"metadata": {"name": name}, "status": {
            "conditions": [{"type": "Ready", "status": ready}],
            "addresses": [{"type": "InternalIP", "address": addr}],
            "capacity": {"memory": "32Gi", "cpu": "8"},
        }}

    def test_selects_local_alias_and_skips_offline_or_external_addresses(self):
        local = self.node("eveo-alpha-dualstack", "198.18.98.2")
        other = self.node("other", "192.0.2.42")
        nodes = [other, self.node("offline", "198.18.91.2", "Unknown"), local]
        with patch.object(gen, "NODENAME", "eveo-alpha-cloud"), patch.object(gen, "INVENTORY_ONLY", True):
            self.assertIs(gen.local_node(nodes), local)
            with self.assertRaises(ValueError):
                gen.local_node([other])
        self.assertEqual(rrd.ready_addresses(nodes), {"eveo-alpha-dualstack": "198.18.98.2"})

    def test_stats_without_admin_proxy_and_disk_cache_expiry(self):
        node = self.node("worker", "198.18.98.2")
        data = {
            rrd.WORKER_API + "/api/v1/nodes": {"items": [node]},
            rrd.WORKER_API + "/api/v1/pods": {"items": [
                {"metadata": {"namespace": "ns", "name": "p"},
                 "spec": {"nodeName": "worker"}, "status": {"phase": "Running"}}]},
            "https://198.18.98.2:10250/stats/summary": {
                "node": {"nodeName": "worker", "fs": {"capacityBytes": 200}},
                "pods": [{"podRef": {"name": "p", "namespace": "ns"},
                          "ephemeral-storage": {"usedBytes": 42}}]},
        }
        state, errors = {}, []
        with patch.object(rrd.ssl, "create_default_context"), patch.object(
            rrd.urllib.request, "build_opener"
        ) as opener:
            opener.return_value.open.side_effect = lambda url, timeout: io.BytesIO(json.dumps(data[url]).encode())
            sampled = rrd.collect_worker(100, {}, state, errors)
        self.assertEqual(errors, [])
        self.assertEqual(sampled[0][0], "worker")
        with patch.object(gen, "INVENTORY_ONLY", True), patch.object(
            gen, "read_json", return_value=state
        ), patch.object(gen.time, "time", side_effect=[120, 290]):
            self.assertEqual(gen._read_kubelet_disk(), ({("ns", "p"): 42}, {"worker": 200}))
            self.assertEqual(gen._read_kubelet_disk(), ({}, {}))


class AppSnapshotTests(unittest.TestCase):
    def test_unscheduled_pod_is_not_assigned_to_the_reporting_host(self):
        pod = {"metadata": {"namespace": "default", "name": "waiting"},
               "spec": {"containers": []}, "status": {"phase": "Pending"}}
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / "apps.json"
            with patch.object(gen, "OUT_APPS", snapshot), patch.object(
                gen, "kc_json", side_effect=lambda *args: {"items": [pod] if args[1] == "pods" else []}
            ), patch.object(gen, "kc_text", return_value=""):
                gen.build_apps()
            self.assertEqual(json.loads(snapshot.read_text())["apps"][0]["pods"][0]["node"], "unscheduled")

    def test_failed_required_query_preserves_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / "apps.json"
            snapshot.write_text('{"apps":[{"name":"existing"}]}')
            before = snapshot.read_bytes()
            for failed_query in range(4):
                responses = [{"items": []}] * 4
                responses[failed_query] = None
                with self.subTest(query=failed_query):
                    with patch.object(gen, "OUT_APPS", snapshot), patch.object(
                        gen, "kc_json", side_effect=iter(responses + [{"items": []}] * 16)
                    ), patch.object(gen, "kc_text", return_value=""):
                        with self.assertRaises(RuntimeError):
                            gen.build_apps()
                    self.assertEqual(snapshot.read_bytes(), before)

    def test_successful_empty_inventory_replaces_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / "apps.json"
            with patch.object(gen, "OUT_APPS", snapshot), patch.object(
                gen, "kc_json", return_value={"items": []}
            ), patch.object(gen, "kc_text", return_value=""):
                self.assertEqual(gen.build_apps(), 0)
            self.assertIn('"apps":[]', snapshot.read_text().replace(" ", ""))
