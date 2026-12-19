import ast
import pathlib
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "patch_ui.py"


class PodPlacementTests(unittest.TestCase):
    def test_service_patch_handles_legacy_and_clean_installations(self):
        tree = ast.parse(SCRIPT.read_text())
        tags = {"Services.pm: lista de servicos", "pvemanagerlib.js: startOnlyServices",
                "pvemanagerlib.js: startOnlyServices dual-stack"}
        body = [s for s in tree.body if
                (isinstance(s, ast.FunctionDef) and s.name == "patch") or
                (isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
                 and any(isinstance(a, ast.Constant) and a.value in tags for a in s.value.args))]
        script = compile(ast.Module(body=body, type_ignores=[]), str(SCRIPT), "exec")
        with tempfile.TemporaryDirectory() as directory:
            service = pathlib.Path(directory) / "Services.pm"
            js = pathlib.Path(directory) / "pvemanagerlib.js"
            for old in (True, False):
                service.write_text("    'cron',\n" + ("    'k3s',\n" if old else "") + "    'ksmtuned',")
                js.write_text("                    startOnlyServices: {\n"
                              "                        pveproxy: true,\n"
                              "                        pvedaemon: true,\n"
                              "                        'pve-cluster': true,\n"
                              + ("                        k3s: true,\n" if old else "") + "                    },")
                for _ in range(2):
                    exec(script, {"SERVICES": service, "JS": js})
                self.assertEqual(service.read_text().count("? 'sufficit-k3s-dualstack' : 'k3s'"), 1)
                self.assertEqual(js.read_text().count("'sufficit-k3s-dualstack': true,"), 1)

    def test_cluster_patch_routes_pods_to_registered_hosts(self):
        source = ast.parse(SCRIPT.read_text())
        block = next(
            stmt for stmt in source.body
            if isinstance(stmt, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "k8s_block" for t in stmt.targets)
        )
        installer = [
            stmt for stmt in source.body
            if (isinstance(stmt, ast.FunctionDef) and stmt.name == "patch")
            or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                and any(isinstance(a, ast.Constant) and a.value == "Cluster.pm: resolve aliases dos hosts de pods"
                        for a in stmt.value.args))
        ]
        with tempfile.TemporaryDirectory() as directory:
            cluster = pathlib.Path(directory) / "Cluster.pm"
            cluster.write_text(ast.literal_eval(block.value))
            patch_code = compile(ast.Module(body=installer, type_ignores=[]), str(SCRIPT), "exec")
            namespace = {"CLUSTER": cluster}
            exec(patch_code, namespace)
            patched = cluster.read_text()
            exec(patch_code, namespace)
            self.assertEqual(patched, cluster.read_text())

        grouping = patched.split("for my $pn (sort keys %pods_by_node) {", 1)[1]
        grouping = grouping.split("for my $e", 1)[0]
        command = "my %pve_nodes = map { $_ => 1 } qw(eveo-cloud castrum-cloud apoint-cloud eveo-dualstack);"
        command += "for my $pn (@ARGV) {" + grouping + 'print "$group\n";}'
        cases = {
            "eveo-dualstack": "eveo-dualstack",
            "castrum-dualstack": "castrum-cloud",
            "apoint-dualstack": "apoint-cloud",
            "eveo-cloud": "eveo-cloud",
            "altatech-dualstack": "Kubernetes",
            "unmapped": "Kubernetes",
        }
        result = subprocess.run(["perl", "-e", command, *cases], check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout.splitlines(), list(cases.values()))
