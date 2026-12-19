#!/usr/bin/env python3
"""
Purpose: snapshot of the Kubernetes cluster for the Proxmox UI (installed as
         /usr/local/sbin/gen-k8s-status.py):
         - status.json : node "Kubernetes" tab (node, kube-system pods, namespaces)
         - apps.json   : applications (Deployments/StatefulSets/DaemonSets/Jobs/
                         bare pods) with replicas, usage, requests/limits,
                         containers, services, DNS and pods. Read by Cluster.pm
                         (/cluster/resources, 'k8sapp' tree type) and K8sApp.pm
                         (/nodes/{node}/k8sapp/{appid}/... panels).
         History (graphs) is NOT produced here anymore: k8s-rrd-collect keeps it
         in RRD on every PVE node. The legacy history.json, pod-history.json and
         node-history.json are removed on the next run.
Usage:   gen-k8s-status.py              # regenerate now (actions, verify)
         gen-k8s-status.py --if-demand  # cron: only while the UI is in use
                                        # (pveproxy access log), or when the
                                        # snapshot is older than 30 min
Read-only, local data; exposes no secrets.
Last modified: 2026-11-14
"""
import datetime
import grp
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import syslog
import tempfile
import time

INVENTORY_ONLY = os.path.isfile("/etc/sufficit/k8s-ui/inventory.yaml") or os.path.isfile(
    "/var/lib/pve-manager/k8s/apps.json"
)
OUT_DIR = "/var/lib/pve-manager/k8s" if INVENTORY_ONLY else "/usr/share/pve-manager/js/k8s"
OUT_STATUS = os.path.join(OUT_DIR, "status.json")
OUT_APPS = os.path.join(OUT_DIR, "apps.json")
OUT_HISTORY = os.path.join(OUT_DIR, "history.json")
OUT_POD_HISTORY = os.path.join(OUT_DIR, "pod-history.json")
OUT_NODE_HISTORY = os.path.join(OUT_DIR, "node-history.json")
K3S = "/usr/local/bin/k3s"
KUBECTL = "/usr/local/sbin/k8s-ui-kubectl"
NODENAME = socket.gethostname().split(".")[0]
RRD_STATE = "/run/k8s-rrd-collect.state.json"

# History (graphs) moved to k8s-rrd-collect (RRD, every PVE node); these JSON
# files are no longer produced and are removed on the next run.
LEGACY_HISTORY = (OUT_HISTORY, OUT_POD_HISTORY, OUT_NODE_HISTORY)

# --if-demand: the snapshot (apps.json/status.json) only feeds the UI, so it is
# regenerated only while someone uses it. Demand = a UI request in the
# pveproxy access log within DEMAND_WINDOW: an AUTHENTICATED request (user
# field set) to /cluster/resources without a type filter (what the resource
# tree polls; Zabbix uses ?type=vm and does not count) or to the k8sapp API.
# Static files do not count: they are public and scanners fetch them. Even
# idle, the snapshot never gets older than MAX_IDLE_AGE.
ACCESS_LOG = "/var/log/pveproxy/access.log"
DEMAND_WINDOW = 300
MAX_IDLE_AGE = 1800
DEMAND_RE = re.compile(
    r'"(?:GET|POST|PUT|DELETE) (?:/api2/\w+/cluster/resources(?:\?type=k8sapp)? '
    r'|/api2/\w+/nodes/[^/ ]+/k8sapp)'
)
USER_RE = re.compile(r"^\S+ \S+ (\S+) \[")
TS_RE = re.compile(r"\[(\d{2})/(\d{2})/(\d{4}):(\d{2}):(\d{2}):(\d{2}) ([+-]\d{4})\]")


def kubectl_command(*args):
    return [KUBECTL, "--pve-inventory", *args] if INVENTORY_ONLY else [KUBECTL, *args]


def kc_json(*args, timeout=20):
    try:
        r = subprocess.run(
            kubectl_command(*args), capture_output=True, text=True, timeout=timeout
        )
        return json.loads(r.stdout) if r.returncode == 0 else None
    except Exception:
        return None


def kc_text(*args, timeout=20):
    try:
        r = subprocess.run(
            kubectl_command(*args), capture_output=True, text=True, timeout=timeout
        )
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def epoch(ts):
    if not ts:
        return None
    try:
        t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return int(t.timestamp())
    except Exception:
        return None


def age(ts):
    if not ts:
        return "—"
    t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    s = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds())
    for div, suf in ((86400, "d"), (3600, "h"), (60, "m")):
        if s >= div:
            return f"{s // div}{suf}"
    return f"{s}s"


def memory_gib(quantity):
    if not quantity:
        return None
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}
    for suffix, factor in units.items():
        if quantity.endswith(suffix):
            return round(float(quantity[: -len(suffix)]) * factor / 1024**3, 1)
    return round(int(quantity) / 1024**3, 1)


def cpu_milli(q):
    """Converte quantity de CPU para milicores (100m -> 100.0, 2 -> 2000.0)."""
    if not q:
        return 0.0
    s = str(q)
    if s.endswith("m"):
        return float(s[:-1])
    if s.endswith("n"):  # nanocores (kubectl top usa 'n' em algumas versões)
        return float(s[:-1]) / 1e6
    if s.endswith("u"):
        return float(s[:-1]) / 1e3
    return float(s) * 1000.0


def mem_bytes(q):
    if not q:
        return 0
    s = str(q)
    mult = {
        "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40,
        "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12,
    }
    for suf, f in mult.items():
        if s.endswith(suf):
            return int(float(s[: -len(suf)]) * f)
    return int(float(s))


def fmt_cpu(v):
    """v em milicores -> '100m' / '1.5'."""
    if v <= 0:
        return "0"
    if v < 1000:
        return f"{v:.0f}m"
    return f"{round(v / 1000, 2):g}"


def fmt_mem(b):
    if b <= 0:
        return "0"
    mib = b / 2**20
    if mib >= 1024:
        return f"{mib / 1024:.1f}Gi"
    return f"{mib:.0f}Mi"


def write_json(path, obj, compact=False):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        # Always compact: json.dumps with indent=None uses the C encoder.
        # indent=1 fell back to the pure-Python encoder and cost ~20 s per run
        # on a 22 MB history.json (2026-11-13). `compact` kept for callers.
        f.write(json.dumps(obj, separators=(",", ":")))
    if INVENTORY_ONLY:
        os.chown(tmp, -1, grp.getgrnam("www-data").gr_gid)
        os.chmod(tmp, 0o640)
    else:
        os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


# ---------------------------------------------------------------- status.json
def local_node(items):
    by_name = {item["metadata"]["name"]: item for item in items}
    for name in (NODENAME, re.sub(r"-cloud$", "-dualstack", NODENAME)):
        if name in by_name:
            return by_name[name]
    if len(items) == 1 and not INVENTORY_ONLY:
        return items[0]
    raise ValueError(f"no Kubernetes node mapped to {NODENAME}")


def mesh_network(nodes):
    root = "/var/lib/sufficit-k3s-dualstack"
    flannel = read_json(root + "/data/agent/etc/flannel/net-conf.json", {})
    service = kc_json("get", "servicecidrs.networking.k8s.io", "kubernetes", "-o", "json")
    cidrs = (service or {}).get("spec", {}).get("cidrs", [])
    if not flannel.get("Network") or not cidrs:
        return {}
    network = ipaddress.ip_network(flannel["Network"])
    iface = ""
    with open(root + "/rancher/k3s/config.yaml", encoding="utf-8") as config:
        for line in config:
            match = re.fullmatch(r'flannel-iface:\s*([\w.-]+)', line.strip())
            if match:
                iface = match[1]
    result = {}
    for nd in nodes:
        name = nd["metadata"]["name"]
        pod_cidrs = nd.get("spec", {}).get("podCIDRs", [])
        if not name.endswith("-dualstack") or not any(
            ipaddress.ip_network(c).subnet_of(network) for c in pod_cidrs if ":" not in c
        ):
            continue
        host = name.removesuffix("-dualstack") + "-cloud"
        ipv4 = next((a["address"] for a in nd["status"]["addresses"]
                     if a["type"] == "InternalIP" and ":" not in a["address"]), None)
        if not ipv4:
            continue
        result[host] = {
            "node-ip": ipv4, "podcidr": str(network), "servicecidr": cidrs[0],
            "backend": flannel.get("Backend", {}).get("Type", ""),
            "podcidr6": flannel.get("IPv6Network"), "servicecidr6": next((s for s in cidrs if ":" in s), None),
        }
        if host == NODENAME:
            result[host]["flannel-iface"] = iface
    return result


def build_status():
    st = {"generated": datetime.datetime.now().isoformat(timespec="seconds")}

    try:
        v = subprocess.run([K3S, "--version"], capture_output=True, text=True, timeout=10)
        st["version"] = v.stdout.split()[2] if v.returncode == 0 else None
    except Exception:
        st["version"] = None

    nodes_raw = kc_json("get", "nodes", "-o", "json")
    if nodes_raw:
        try:
            nd = local_node(nodes_raw["items"])
            conds = {c["type"]: c["status"] for c in nd["status"]["conditions"]}
            addrs = {a["type"]: a["address"] for a in nd["status"]["addresses"]}
            ni = nd["status"]["nodeInfo"]
            st["node"] = {
                "name": nd["metadata"]["name"],
                "ready": conds.get("Ready") == "True",
                "internalIP": addrs.get("InternalIP"),
                "hostname": addrs.get("Hostname"),
                "kubelet": ni.get("kubeletVersion"),
                "os": ni.get("osImage"),
                "kernel": ni.get("kernelVersion"),
                "runtime": ni.get("containerRuntimeVersion"),
                "roles": [
                    k.replace("node-role.kubernetes.io/", "")
                    for k in nd["metadata"]["labels"]
                    if k.startswith("node-role.kubernetes.io/")
                ],
                "cpu": nd["status"]["capacity"].get("cpu"),
                "memoryGiB": memory_gib(nd["status"]["capacity"].get("memory")),
            }
            if INVENTORY_ONLY:
                st["network"] = mesh_network(nodes_raw["items"])
        except Exception as e:
            st["node_error"] = str(e)

    pods_raw = kc_json("get", "pods", "-A", "-o", "json")
    if pods_raw:
        try:
            items = pods_raw["items"]
            ns_counts = {}
            sys_pods = []
            for p in items:
                ns = p["metadata"]["namespace"]
                cs = p["status"].get("containerStatuses", [])
                ready = sum(1 for c in cs if c.get("ready"))
                total = len(p["spec"]["containers"])
                restarts = sum(c.get("restartCount", 0) for c in cs)
                phase = p["status"].get("phase", "?")
                a, b = ns_counts.get(ns, (0, 0))
                ns_counts[ns] = (a + ready, b + total)
                if ns == "kube-system":
                    sys_pods.append(
                        {
                            "name": p["metadata"]["name"],
                            "ready": f"{ready}/{total}",
                            "status": phase,
                            "restarts": restarts,
                            "age": age(p["metadata"].get("creationTimestamp")),
                        }
                    )
            st["namespaces"] = {k: f"{v[0]}/{v[1]}" for k, v in sorted(ns_counts.items())}
            st["systemPods"] = sorted(sys_pods, key=lambda x: x["name"])
        except Exception as e:
            st["pods_error"] = str(e)

    write_json(OUT_STATUS, st)


# --------------------------------------------------------------- apoio a apps
_NODES_CACHE = None


def k8s_nodes():
    """Itens de `kubectl get nodes` (uma leitura por execucao)."""
    global _NODES_CACHE
    if _NODES_CACHE is None:
        d = kc_json("get", "nodes", "-o", "json") or {}
        _NODES_CACHE = d.get("items") or []
    return _NODES_CACHE


def node_capacity(name=None):
    """(cpus, bytes de memória) do nó Kubernetes `name` (padrão: este host).

    Seleciona o nó PELO NOME: em cluster multi-nó, items[0] é o primeiro da
    lista (não este host) e todos os hosts exibiam a capacidade do mesmo nó.
    Sem correspondência (nome do nó != hostname) com vários nós, cai para os
    números do próprio host em vez de adivinhar outro nó.
    """
    name = name or NODENAME
    items = k8s_nodes()
    pick = next((n for n in items if (n.get("metadata") or {}).get("name") == name), None)
    if pick is None and name == NODENAME:
        try:
            pick = local_node(items)
        except ValueError:
            pass
    try:
        cap = pick["status"]["capacity"]
        return float(cap.get("cpu") or 0) or 1.0, mem_bytes(cap.get("memory"))
    except Exception:
        try:
            mem = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except Exception:
            mem = 0
        return float(os.cpu_count() or 1), mem


def pod_metrics():
    """{(ns, pod): (milicores, bytes)} via metrics-server; vazio se indisponível."""
    out = kc_text("top", "pods", "-A", "--no-headers")
    res = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4:
            ns, name, cpu, mem = parts[0], parts[1], parts[2], parts[3]
            res[(ns, name)] = (cpu_milli(cpu), mem_bytes(mem))
    return res


def host_disk():
    """(usado, total) em bytes do rootfs deste host, como o PVE (statfs de /)."""
    try:
        st = os.statvfs("/")
        total = st.f_blocks * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        return int(used), int(total)
    except Exception:
        return 0, 0


_KUBELET_DISK_CACHE = None


def kubelet_disk():
    """Disco efêmero por pod via stats/summary do kubelet de CADA nó.

    Retorna ({(ns, pod): used_bytes}, {nó: capacidade_do_fs_em_bytes}).
    Consulta todos os nós em paralelo (os pods de outros nós só aparecem no
    kubelet deles). Tolerante a falha: um nó que não responde é ignorado.
    Memorizado por execução (build_apps e build_node_history compartilham).
    """
    global _KUBELET_DISK_CACHE
    if _KUBELET_DISK_CACHE is None:
        _KUBELET_DISK_CACHE = _read_kubelet_disk()
    return _KUBELET_DISK_CACHE


def _read_node_summary(node):
    try:
        raw = kc_text(
            "get", "--raw", f"/api/v1/nodes/{node}/proxy/stats/summary", timeout=15
        )
        return node, json.loads(raw)
    except Exception:
        return node, None


def _read_kubelet_disk():
    if INVENTORY_ONLY:
        # The RRD worker already fetched /stats/summary. No nodes/proxy access.
        record = read_json(RRD_STATE, {}).get("@storage")
        if not record or time.time() - record[0] > 180:
            return {}, {}
        return {(ns, pod): used for ns, pod, used in record[2]}, record[1]

    from concurrent.futures import ThreadPoolExecutor

    names = [
        (n.get("metadata") or {}).get("name") for n in k8s_nodes()
    ] or [NODENAME]
    names = [n for n in names if n]
    pods, caps = {}, {}
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(names)))) as ex:
        results = list(ex.map(_read_node_summary, names))
    for node, d in results:
        if not d:
            continue
        fs = (d.get("node") or {}).get("fs") or {}
        caps[node] = int(fs.get("capacityBytes") or 0)
        for p in d.get("pods") or []:
            ref = p.get("podRef") or {}
            key = (ref.get("namespace"), ref.get("name"))
            if not all(key):
                continue
            used = (p.get("ephemeral-storage") or {}).get("usedBytes")
            if used is not None:
                pods[key] = int(used)
    return pods, caps


def cluster_dns():
    """IP do serviço de DNS do cluster (coredns/kube-dns)."""
    svcs = kc_json("get", "svc", "-n", "kube-system", "-o", "json") or {"items": []}
    for s in svcs.get("items", []):
        if s["metadata"]["name"] in ("kube-dns", "coredns", "rke2-coredns-rke2-coredns"):
            return s.get("spec", {}).get("clusterIP")
    return None


def collect_events():
    """Eventos do cluster agrupados por (namespace, objeto); 'Task History' da UI."""
    raw = kc_json("get", "events", "-A", "-o", "json") or {"items": []}
    byobj = {}
    for e in raw.get("items", []):
        meta = e.get("metadata", {})
        io = e.get("involvedObject", {}) or {}
        ts = e.get("lastTimestamp") or e.get("eventTime") or meta.get("creationTimestamp")
        byobj.setdefault((io.get("namespace"), io.get("name")), []).append(
            {
                "type": e.get("type") or "Normal",
                "reason": e.get("reason") or "?",
                "message": (e.get("message") or "").strip(),
                "count": e.get("count") or 1,
                "ts": epoch(ts),
                "age": age(ts),
                "kind": io.get("kind"),
            }
        )
    for lst in byobj.values():
        lst.sort(key=lambda x: x["ts"] or 0, reverse=True)
    return byobj


def svc_matches(svc, pod_labels):
    sel = (svc.get("spec") or {}).get("selector") or {}
    if not sel:
        return False
    return all(pod_labels.get(k) == v for k, v in sel.items())


def fmt_ports(svc):
    out = []
    for p in (svc.get("spec") or {}).get("ports", []) or []:
        s = f"{p.get('port')}"
        tp = p.get("targetPort")
        if tp is not None and str(tp) != str(p.get("port")):
            s += f"->{tp}"
        if p.get("nodePort"):
            s += f" (node {p['nodePort']})"
        s += f"/{p.get('protocol', 'TCP')}"
        out.append(s)
    return ", ".join(out)


# ------------------------------------------------------------------ apps.json
def require_app_resources(resource):
    result = kc_json("get", resource, "-A", "-o", "json")
    if not isinstance(result, dict) or not isinstance(result.get("items"), list):
        raise RuntimeError(f"Could not list Kubernetes {resource}; keeping previous app snapshot")
    return result


def build_apps():
    ctrls = require_app_resources("deployments,statefulsets,daemonsets")
    rs = require_app_resources("replicasets")
    pods = require_app_resources("pods")
    svcs = require_app_resources("svc")

    node_cpus, node_mem = node_capacity()
    metrics = pod_metrics()
    pod_disk, disk_caps = kubelet_disk()
    local = local_node(k8s_nodes())["metadata"]["name"] if INVENTORY_ONLY else NODENAME
    host_cap = disk_caps.get(local) or host_disk()[1]
    dns_ip = cluster_dns()
    events = {} if INVENTORY_ONLY else collect_events()

    # ReplicaSet -> Deployment controlador (pods apontam para o RS, não para o Deploy)
    rs_owner = {}
    for it in rs.get("items", []):
        ns = it["metadata"]["namespace"]
        name = it["metadata"]["name"]
        for ow in it["metadata"].get("ownerReferences") or []:
            if ow.get("kind") == "Deployment":
                rs_owner[(ns, name)] = ow["name"]

    apps = {}

    def get_app(ns, kind, name):
        key = (ns, kind, name)
        if key not in apps:
            apps[key] = {
                "id": f"k8sapp/{ns}/{name}",
                "appid": f"{ns}:{name}",
                "name": name,
                "namespace": ns,
                "kind": kind,
                "node": NODENAME,
                "replicas": {"desired": 0, "ready": 0},
                "requests": {"cpu": 0.0, "memory": 0},
                "limits": {"cpu": 0.0, "memory": 0},
                "pods": [],
                "containers": [],
                "images": [],
                "volumes": [],
                "services": [],
                "labels": {},
                "annotations": {},
                "spec": {},
                "_restarts": 0,
                "_cpu": 0.0,
                "_mem": 0,
                "_disk": 0,
                "_disklim": 0,
                "_start": None,
                "_podlabels": {},
            }
        return apps[key]

    for it in ctrls.get("items", []):
        ns = it["metadata"]["namespace"]
        name = it["metadata"]["name"]
        kind = it.get("kind", "?")
        app = get_app(ns, kind, name)
        stt = it.get("status", {})
        spec = it.get("spec", {}) or {}
        if kind == "DaemonSet":
            app["replicas"]["desired"] = stt.get("desiredNumberScheduled") or 0
            app["replicas"]["ready"] = stt.get("numberReady") or 0
        else:
            app["replicas"]["desired"] = spec.get("replicas") or 0
            app["replicas"]["ready"] = stt.get("readyReplicas") or 0

        app["labels"] = it["metadata"].get("labels") or {}
        app["annotations"] = {
            k: v
            for k, v in (it["metadata"].get("annotations") or {}).items()
            if not INVENTORY_ONLY and k != "kubectl.kubernetes.io/last-applied-configuration"
        }
        pod_spec = ((spec.get("template") or {}).get("spec")) or {}
        strategy = spec.get("strategy") or spec.get("updateStrategy") or {}
        app["spec"] = {
            "strategy": strategy.get("type") or "—",
            "serviceAccount": pod_spec.get("serviceAccountName") or "default",
            "restartPolicy": pod_spec.get("restartPolicy") or "Always",
            "priorityClass": pod_spec.get("priorityClassName") or "—",
            "nodeSelector": ", ".join(
                f"{k}={v}" for k, v in (pod_spec.get("nodeSelector") or {}).items()
            )
            or "—",
            "dnsPolicy": pod_spec.get("dnsPolicy") or "ClusterFirst",
            "hostNetwork": bool(pod_spec.get("hostNetwork")),
            "revision": (it["metadata"].get("annotations") or {}).get(
                "deployment.kubernetes.io/revision"
            ),
            "generation": it["metadata"].get("generation"),
            "creationTimestamp": it["metadata"].get("creationTimestamp"),
        }

    for p in pods.get("items", []):
        meta = p["metadata"]
        ns = meta["namespace"]
        pname = meta["name"]
        kind = aname = None
        owner = (meta.get("ownerReferences") or [None])[0]
        if owner:
            okind = owner.get("kind")
            oname = owner.get("name")
            if okind == "ReplicaSet":
                dep = rs_owner.get((ns, oname))
                if dep:
                    kind, aname = "Deployment", dep
            elif okind in ("Deployment", "StatefulSet", "DaemonSet", "Job"):
                kind, aname = okind, oname
        if not kind:
            kind, aname = "Pod", pname  # pod solto/estático: aparece como aplicação própria
        app = get_app(ns, kind, aname)

        status = p.get("status", {}) or {}
        spec = p.get("spec", {}) or {}
        cs = status.get("containerStatuses", []) or []
        cs_by_name = {c.get("name"): c for c in cs}
        total = len(spec.get("containers", []) or [])
        ready = sum(1 for c in cs if c.get("ready"))
        restarts = sum(c.get("restartCount", 0) for c in cs)
        phase = status.get("phase", "?")

        pod_containers = []  # contêineres DESTE pod (app["containers"] é da aplicação)
        for c in spec.get("containers", []) or []:
            res = c.get("resources") or {}
            rr = res.get("requests") or {}
            ll = res.get("limits") or {}
            app["requests"]["cpu"] += cpu_milli(rr.get("cpu"))
            app["requests"]["memory"] += mem_bytes(rr.get("memory"))
            app["limits"]["cpu"] += cpu_milli(ll.get("cpu"))
            app["limits"]["memory"] += mem_bytes(ll.get("memory"))
            image = c.get("image") or "—"
            if image not in app["images"]:
                app["images"].append(image)
            cst = cs_by_name.get(c.get("name")) or {}
            state = next(iter((cst.get("state") or {}).keys()), "unknown")
            pod_containers.append(
                {
                    "name": c.get("name"),
                    "image": image,
                    "state": state,
                    "ready": bool(cst.get("ready")),
                    "restarts": cst.get("restartCount", 0),
                }
            )
            if not any(x["name"] == c.get("name") for x in app["containers"]):
                app["containers"].append(
                    {
                        "name": c.get("name"),
                        "image": image,
                        "state": state,
                        "ready": bool(cst.get("ready")),
                        "restarts": cst.get("restartCount", 0),
                        "requests": {
                            "cpu": fmt_cpu(cpu_milli(rr.get("cpu"))),
                            "memory": fmt_mem(mem_bytes(rr.get("memory"))),
                        },
                        "limits": {
                            "cpu": fmt_cpu(cpu_milli(ll.get("cpu"))),
                            "memory": fmt_mem(mem_bytes(ll.get("memory"))),
                        },
                    }
                )

        for v in spec.get("volumes", []) or []:
            kinds = [k for k in v.keys() if k != "name"]
            vkind = kinds[0] if kinds else "—"
            detail = ""
            if vkind == "persistentVolumeClaim":
                detail = (v.get(vkind) or {}).get("claimName") or ""
            elif vkind == "configMap":
                detail = (v.get(vkind) or {}).get("name") or ""
            elif vkind == "secret":
                detail = (v.get(vkind) or {}).get("secretName") or ""
            elif vkind == "hostPath":
                detail = (v.get(vkind) or {}).get("path") or ""
            entry = {"name": v.get("name"), "kind": vkind, "detail": detail}
            if entry not in app["volumes"]:
                app["volumes"].append(entry)

        cpu_m, mem_b = metrics.get((ns, pname), (0.0, 0))
        disk_b = pod_disk.get((ns, pname), 0)
        app["_disk"] += disk_b
        # teto de disco do POD: limite ephemeral-storage declarado ou, sem
        # limite, a capacidade do sistema de arquivos do no onde ele roda.
        # A Pending pod without a scheduler assignment belongs to no PVE host.
        pod_node = spec.get("nodeName") or "unscheduled"
        pod_lim_disk = sum(
            mem_bytes(((c.get("resources") or {}).get("limits") or {}).get("ephemeral-storage"))
            for c in (spec.get("containers") or [])
        )
        app["_disklim"] += pod_lim_disk
        # limites efetivos do POD (mesma regra da aplicacao: limite declarado
        # ou, sem limite, a capacidade do no) para os graficos por pod.
        pod_lim_cpu = sum(
            cpu_milli(((c.get("resources") or {}).get("limits") or {}).get("cpu"))
            for c in (spec.get("containers") or [])
        )
        pod_lim_mem = sum(
            mem_bytes(((c.get("resources") or {}).get("limits") or {}).get("memory"))
            for c in (spec.get("containers") or [])
        )
        app["_cpu"] += cpu_m
        app["_mem"] += mem_b
        start = epoch(status.get("startTime") or meta.get("creationTimestamp"))
        if start and (app["_start"] is None or start < app["_start"]):
            app["_start"] = start
        app["_podlabels"].update(meta.get("labels") or {})

        app["pods"].append(
            {
                "name": pname,
                "ready": f"{ready}/{total}",
                "status": phase,
                "restarts": restarts,
                "age": age(meta.get("creationTimestamp")),
                "node": pod_node,
                "ip": status.get("podIP") or "—",
                "hostip": status.get("hostIP") or "—",
                "cpu": fmt_cpu(cpu_m),
                "mem": fmt_mem(mem_b),
                # valores numericos para pod-history.json (graficos do pod)
                "cpuMilli": int(round(cpu_m)),
                "memBytes": int(mem_b),
                "diskBytes": int(disk_b),
                "diskMax": int(pod_lim_disk) if pod_lim_disk > 0 else int(disk_caps.get(pod_node, 0)),
                "cpuMax": round(pod_lim_cpu / 1000.0, 3) if pod_lim_cpu > 0 else node_cpus,
                "memMax": int(pod_lim_mem) if pod_lim_mem > 0 else int(node_mem),
                "starttime": start,
                "images": [c.get("image") for c in (spec.get("containers") or [])],
                "containers": pod_containers,
            }
        )
        app["_restarts"] += restarts

    # serviços que selecionam os pods da aplicação
    for app in apps.values():
        labels = app["_podlabels"]
        if not labels:
            continue
        for s in svcs.get("items", []):
            if s["metadata"]["namespace"] != app["namespace"]:
                continue
            if not svc_matches(s, labels):
                continue
            sspec = s.get("spec") or {}
            app["services"].append(
                {
                    "name": s["metadata"]["name"],
                    "type": sspec.get("type") or "ClusterIP",
                    "clusterIP": sspec.get("clusterIP") or "—",
                    "ports": fmt_ports(s),
                    "externalIPs": ", ".join(sspec.get("externalIPs") or []) or "—",
                }
            )

    # eventos (Task History): do workload e de cada pod da aplicação
    def obj_events(name, limit=12):
        return (events.get((None, name)) or [])[:limit] + (
            events.get((app_ns, name)) or []
        )[:limit]

    for app in apps.values():
        app_ns = app["namespace"]
        seen = set()
        evs = []
        for ev in obj_events(app["name"]) + [
            e for p in app["pods"] for e in obj_events(p["name"], limit=6)
        ]:
            key = (ev["ts"], ev["type"], ev["reason"], ev["message"])
            if key in seen:
                continue
            seen.add(key)
            evs.append(ev)
        evs.sort(key=lambda x: x["ts"] or 0, reverse=True)
        app["events"] = evs[:60]
        for p in app["pods"]:
            p["events"] = obj_events(p["name"], limit=8)

    now = int(datetime.datetime.now().timestamp())
    out = []
    for a in apps.values():
        d, r = a["replicas"]["desired"], a["replicas"]["ready"]
        if a["kind"] in ("Deployment", "StatefulSet", "DaemonSet"):
            ok = (d == 0 and r == 0) or (d > 0 and r >= d)
        elif a["kind"] == "Pod":
            ok = bool(a["pods"]) and all(p["status"] == "Running" for p in a["pods"])
        else:  # Job e afins
            ok = True
        # escalado a zero = parado de verdade (menu de contexto mostra Start)
        if a["kind"] in ("Deployment", "StatefulSet") and d == 0 and r == 0:
            a["status"] = "stopped"
        else:
            a["status"] = "ok" if ok else "degraded"

        # limites efetivos: o limite declarado ou, sem limite, a capacidade do nó
        lim_cpu_cores = a["limits"]["cpu"] / 1000.0
        lim_mem = a["limits"]["memory"]
        a["cpus"] = round(lim_cpu_cores, 3) if lim_cpu_cores > 0 else node_cpus
        a["maxmem"] = lim_mem if lim_mem > 0 else node_mem
        a["cpucores"] = round(a["_cpu"] / 1000.0, 4)
        a["cpu"] = round(a["cpucores"] / a["cpus"], 6) if a["cpus"] else 0
        a["mem"] = a["_mem"]
        a["disk"] = a["_disk"]
        a["maxdisk"] = a["_disklim"] if a["_disklim"] > 0 else host_cap
        a["uptime"] = max(0, now - a["_start"]) if a["_start"] else 0
        a["podsReady"] = sum(1 for p in a["pods"] if p["status"] == "Running")
        a["podsTotal"] = len(a["pods"])

        a["requestsRaw"] = dict(a["requests"])
        a["limitsRaw"] = dict(a["limits"])
        a["requests"] = {
            "cpu": fmt_cpu(a["requests"]["cpu"]),
            "memory": fmt_mem(a["requests"]["memory"]),
        }
        a["limits"] = {
            "cpu": fmt_cpu(a["limits"]["cpu"]),
            "memory": fmt_mem(a["limits"]["memory"]),
        }
        a["dns"] = {
            "nameserver": dns_ip or "—",
            "policy": a["spec"].get("dnsPolicy", "ClusterFirst"),
            "searchdomain": f"{a['namespace']}.svc.cluster.local svc.cluster.local cluster.local",
            "clusterDomain": "cluster.local",
        }
        a["restarts"] = a.pop("_restarts")
        a.pop("_cpu", None)
        a.pop("_mem", None)
        a.pop("_disk", None)
        a.pop("_disklim", None)
        a.pop("_start", None)
        a.pop("_podlabels", None)
        a["pods"].sort(key=lambda x: x["name"])
        a["services"].sort(key=lambda x: x["name"])
        out.append(a)

    out.sort(key=lambda a: (a["namespace"], a["kind"], a["name"]))
    write_json(
        OUT_APPS,
        {"generated": datetime.datetime.now().isoformat(timespec="seconds"), "apps": out},
    )
    return len(out)


def ui_demand(now):
    """Last UI request time seen in the tail of the pveproxy access log."""
    try:
        with open(ACCESS_LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 512 * 1024))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        if not DEMAND_RE.search(line):
            continue
        u = USER_RE.match(line)
        if not u or u.group(1) == "-":
            continue
        m = TS_RE.search(line)
        if not m:
            continue
        d, mo, y, hh, mi, ss, tz = m.groups()
        ts = datetime.datetime(int(y), int(mo), int(d), int(hh), int(mi), int(ss),
                               tzinfo=datetime.datetime.strptime(tz, "%z").tzinfo)
        return ts.timestamp()
    return None


def cleanup_legacy_history():
    for path in LEGACY_HISTORY:
        try:
            os.unlink(path)
            print(f"removed legacy {path}")
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    if "--if-demand" in sys.argv:
        now = time.time()
        last = ui_demand(now)
        try:
            age = now - os.path.getmtime(OUT_APPS)
        except OSError:
            age = None
        if (last is None or now - last > DEMAND_WINDOW) and age is not None and age < MAX_IDLE_AGE:
            print(f"idle: no UI request in {DEMAND_WINDOW}s, snapshot age {int(age)}s")
            sys.exit(0)
    cleanup_legacy_history()
    try:
        n = build_apps()
    except RuntimeError as exc:
        syslog.openlog("gen-k8s-status")
        syslog.syslog(syslog.LOG_ERR, str(exc))
        sys.exit(str(exc))
    build_status()
    print(f"ok: {OUT_STATUS} / {OUT_APPS} ({n} apps)")
