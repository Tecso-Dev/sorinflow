"""Every path the API serves at the origin root has to be named in the Ingress.

Before phase 4, `/` went to the backend and only /panel and /_next went to the
new web pod, so anything the API added at the root just worked. The switchover
turns that around: `/` is the new site now, and the backend keeps only the
paths the Ingress lists. A route added to app/main.py and not added there no
longer falls back — it 404s out of Next, in production, on a path that works
perfectly in every local run (where there is no Ingress at all).

So this reads the routes and mounts out of the running app and checks each one
against k8s/base/ingress.yaml, rather than against a list written out by hand
that would go stale the same way.
"""
import os
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_test_ingress_routes.db")
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

INGRESS = Path(__file__).resolve().parent.parent / "k8s" / "base" / "ingress.yaml"

# Paths the new site owns even though the API also answers them: the whole
# point of the switchover is that these now come from Next.
HANDED_OVER = {"/", "/portal", "/robots.txt", "/sitemap.xml", "/og.png", "/favicon.ico"}


def _ingress_paths():
    """Every rule of every https Ingress, with the router priority Traefik
    would give it.

    Traefik does not rank by specificity. Each path becomes a router whose
    priority is the LENGTH of its rule string unless the Ingress carries
    `router.priority`, and `PathPrefix(`/`)` is 15 characters — so an Exact
    rule shorter than that loses to the catch-all. That is not a hypothetical:
    /health (15, tied) and /ready (14) answered from Next with a 404 on the
    live site, and because scripts/deploy_k8s.sh verifies itself by probing
    /health, the deploy failed at its last step and deleted every
    NetworkPolicy. The first version of this test modelled longest-prefix,
    which is the intuitive rule and not the one in force, so it passed.
    """
    out = []
    for doc in yaml.safe_load_all(INGRESS.read_text(encoding="utf-8")):
        if not (isinstance(doc, dict) and doc.get("kind") == "Ingress"):
            continue
        ann = doc["metadata"].get("annotations", {})
        if ann.get("traefik.ingress.kubernetes.io/router.entrypoints") != "websecure":
            continue
        explicit = ann.get("traefik.ingress.kubernetes.io/router.priority")
        for r in doc["spec"]["rules"][0]["http"]["paths"]:
            rule = (f"Path(`{r['path']}`)" if r["pathType"] == "Exact"
                    else f"PathPrefix(`{r['path']}`)")
            out.append({
                "path": r["path"],
                "type": r["pathType"],
                "service": r["backend"]["service"]["name"],
                "priority": int(explicit) if explicit else len(rule),
            })
    assert out, "no websecure Ingress in k8s/base/ingress.yaml"
    return out


def _service_for(path: str) -> str | None:
    """Which service a request for `path` reaches, by Traefik's own ranking:
    every matching router competes, and the highest priority wins."""
    best, name = -1, None
    for r in _ingress_paths():
        p = r["path"].rstrip("/") or "/"
        if r["type"] == "Exact":
            hit = path == r["path"]
        else:
            hit = p == "/" or path == r["path"] or path == p or path.startswith(p + "/")
        if hit and r["priority"] > best:
            best, name = r["priority"], r["service"]
    return name


def _api_root_paths():
    """Every root-level path the app answers **in this process**.

    The four StaticFiles mounts register inside a try/except that only warns,
    so a mount whose directory is missing is simply absent here — /downloads
    went unchecked on CI for exactly that reason until DOWNLOADS_PATH was set
    there. Routes with path parameters are skipped: the Ingress matches by
    prefix and those all live under one."""
    import app.main as m
    out = set()
    for route in m.app.routes:
        path = getattr(route, "path", None)
        if path and path.startswith("/") and "{" not in path:
            out.add(path)
    return out


def test_every_root_path_the_api_serves_is_routed_to_it():
    served = {p for p in _api_root_paths() if p not in HANDED_OVER}
    missing = sorted(p for p in served if _service_for(p) != "backend")
    assert not missing, (
        "these reach the new site instead of the API and will 404 in production, "
        f"but work locally: {missing}. Add each to k8s/base/ingress.yaml, or to "
        "HANDED_OVER here if the new site is meant to own it."
    )


def test_the_divar_login_routes_still_go_to_the_worker():
    """They need the worker's Chromium and its cookie jar; the api pods have
    neither (k8s/base/worker.yaml)."""
    for p in ("/api/auth/login", "/api/auth/verify", "/api/auth/refresh"):
        assert _service_for(p) == "worker", p


def test_the_new_site_owns_the_root_and_the_panel():
    for p in ("/", "/panel", "/panel/crm", "/portal", "/_next/static/x.js",
              "/robots.txt", "/sitemap.xml", "/og.png", "/icons/icon-192.png", "/sw.js"):
        assert _service_for(p) == "web", p


def test_the_old_panel_and_the_file_mounts_stay_on_the_api():
    """/dashboard is the old panel, kept for two weeks after the switchover;
    the three mounts are files Next has never heard of."""
    for p in ("/dashboard/", "/dashboard/index.html", "/images/a.jpg",
              "/downloads/forwarder.apk", "/email-assets/hero-auth.png"):
        assert _service_for(p) == "backend", p


def test_a_public_path_still_reaches_the_api_with_a_trailing_slash():
    """A person typing sorinflow.com/health/ or a monitor configured with a
    trailing slash must not be handed the new site's 404. Prefix rules cover
    their own subtree; the Exact ones do not, which is the trap."""
    for p in ("/api/", "/dashboard", "/images", "/email-assets/"):
        assert _service_for(p) == "backend", p


def test_a_prefix_rule_does_not_capture_a_longer_word():
    """Prefix matches whole segments, so /dashboardx is not the old panel and
    must fall through to the new site rather than quietly reaching the API."""
    assert _service_for("/dashboardx") == "web"
    assert _service_for("/apiary") == "web"


@pytest.mark.parametrize("name", ["sorinflow-ingress-http", "sorinflow-ingress-https",
                                  "sorinflow-ingress-catchall"])
def test_the_staging_overlay_can_still_find_the_host_it_patches(name):
    """k8s/overlays/staging/kustomization.yaml replaces /spec/rules/0/host by
    index; a second rule added above would send staging's traffic to the
    production hostname without failing anything."""
    for doc in yaml.safe_load_all(INGRESS.read_text(encoding="utf-8")):
        if isinstance(doc, dict) and doc.get("metadata", {}).get("name") == name:
            rules = doc["spec"]["rules"]
            assert len(rules) == 1, f"{name} has {len(rules)} rules; staging patches rule 0 only"
            assert rules[0]["host"] == "sorinflow.com"
            return
    raise AssertionError(f"{name} is missing from k8s/base/ingress.yaml")


def test_the_catchall_is_outranked_by_every_named_path():
    """The bug that cost the cluster its NetworkPolicies, stated directly: no
    path the API serves may lose to `/` because its rule string is short."""
    rules = _ingress_paths()
    catchall = next(r for r in rules if r["path"] == "/")
    assert catchall["priority"] == 1, \
        "the catch-all must carry an explicit low router.priority, not a length"
    for r in rules:
        if r["path"] != "/":
            assert r["priority"] > catchall["priority"], f"{r['path']} does not outrank /"


def test_the_shortest_backend_paths_still_reach_the_api():
    """/ready is 14 characters as a Traefik rule and /health is 15 — both at
    or under `PathPrefix(`/`)`. They are the two this went wrong on, and they
    are what the deploy verifies itself with."""
    for p in ("/health", "/ready"):
        assert _service_for(p) == "backend", p


def test_the_catchall_is_applied_before_the_ingress_that_gives_up_the_root():
    """kubectl applies one file's documents in order, and kustomize orders
    same-kind resources by name.

    That matters for exactly one moment: the deploy that first introduces the
    catch-all also rewrites sorinflow-ingress-https to drop `/`. If the https
    Ingress goes out first, nothing holds `/` until the catch-all lands a
    moment later, and the live site answers 404 to everybody for about two
    seconds. scripts/deploy_k8s.sh no longer relies on the name for that — it
    puts the router.priority "1" Ingress first whatever it is called (the
    tests below) — but `sorinflow-ingress-catchall` sorting ahead of `-http`
    and `-https` keeps the rendered overlay itself in a safe order for anything
    that applies it as it comes, so it stays pinned here as well.
    """
    names = []
    for doc in yaml.safe_load_all(INGRESS.read_text(encoding="utf-8")):
        if isinstance(doc, dict) and doc.get("kind") == "Ingress":
            names.append(doc["metadata"]["name"])
    catchall = [n for n in names if "catchall" in n]
    assert len(catchall) == 1, f"expected one catch-all Ingress, found {catchall}"
    others = [n for n in names if n != catchall[0]]
    assert catchall[0] == min(names), (
        f"{catchall[0]} must sort before {others} so kubectl creates it first; "
        "otherwise the switchover deploy leaves `/` unrouted for a moment and "
        "the whole site 404s."
    )


def _script_function(script: str, name: str) -> str:
    import re
    m = re.search(r"^%s\(\) \{\n.*?\n\}\n" % re.escape(name), script, re.M | re.S)
    assert m, f"{name}() not found in scripts/deploy_k8s.sh"
    return m.group(0)


def _run_deploy_helpers(stdin: str, command: str) -> str:
    """Runs `command` in bash with scripts/deploy_k8s.sh's own Ingress helpers
    (extracted verbatim, so this tests the script and not a copy of it)
    defined, `stdin` on its standard input; returns what it printed."""
    import re
    import subprocess

    root = INGRESS.parent.parent.parent
    script = (root / "scripts" / "deploy_k8s.sh").read_text(encoding="utf-8")
    catch_all = re.search(r"^CATCH_ALL=.*$", script, re.M)
    assert catch_all, "CATCH_ALL not found in scripts/deploy_k8s.sh"
    helpers = "".join(_script_function(script, n) for n in ("select_doc", "reject_doc")) \
        + catch_all.group(0) + "\n" + _script_function(script, "ingresses_catch_all_first")
    out = subprocess.run(["bash", "-c", helpers + command],
                         input=stdin, capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    return out.stdout


@pytest.mark.parametrize("overlay", ["production", "staging"])
def test_the_deploy_applies_the_catch_all_ingress_before_the_others(overlay):
    """scripts/deploy_k8s.sh's own helpers (extracted verbatim) over a real
    render: the Ingress holding `/` at router.priority "1" comes first, every
    Ingress comes out exactly once and unchanged. In name order, https lost
    `/` before web existed and the site answered 404 for two seconds on the
    deploy that moved it (k3d rehearsal)."""
    import shutil
    import subprocess

    root = INGRESS.parent.parent.parent
    script = (root / "scripts" / "deploy_k8s.sh").read_text(encoding="utf-8")
    assert 'ingresses_catch_all_first < "$RENDERED"' in script

    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl not on PATH — present locally and on GitHub runners")
    rendered = subprocess.run([kubectl, "kustomize", f"k8s/overlays/{overlay}"],
                              cwd=root, capture_output=True, text=True, timeout=30)
    assert rendered.returncode == 0, rendered.stderr
    out = _run_deploy_helpers(rendered.stdout, "ingresses_catch_all_first")

    ordered = [d for d in yaml.safe_load_all(out) if d]
    given = [d for d in yaml.safe_load_all(rendered.stdout) if isinstance(d, dict) and d.get("kind") == "Ingress"]
    assert [d["metadata"]["name"] for d in ordered][0] == "sorinflow-ingress-catchall"
    assert sorted(ordered, key=lambda d: d["metadata"]["name"]) == \
        sorted(given, key=lambda d: d["metadata"]["name"])


def _ingress_doc(name: str, entrypoint: str, paths: list[str], priority: str | None = None) -> str:
    """One Ingress the way `kubectl kustomize` writes it: keys sorted, the
    annotation values quoted, documents separated by a bare `---`."""
    ann = f"    traefik.ingress.kubernetes.io/router.entrypoints: {entrypoint}\n"
    if priority is not None:
        ann += f'    traefik.ingress.kubernetes.io/router.priority: "{priority}"\n'
    rules = "".join(
        f"      - backend:\n          service:\n            name: web\n            port:\n"
        f"              number: 3000\n        path: {p}\n        pathType: Prefix\n"
        for p in paths)
    return (f"apiVersion: networking.k8s.io/v1\nkind: Ingress\nmetadata:\n  annotations:\n{ann}"
            f"  labels:\n    app.kubernetes.io/component: ingress\n  name: {name}\n  namespace: sorinflow\n"
            f"spec:\n  ingressClassName: traefik\n  rules:\n  - host: sorinflow.com\n    http:\n"
            f"      paths:\n{rules}")


def _docs(stream: str) -> list[str]:
    """The raw text of each document in a `---`-separated stream, unparsed, so
    a comparison catches any byte the helpers might have changed."""
    import re
    return [d for d in re.split(r"(?m)^---[ \t]*\n", stream) if d.strip()]


def _root_unrouted_while_applying(live: dict[str, str], applied: list[str]) -> list[str]:
    """kubectl applies the documents one at a time. Starting from the Ingresses
    in `live` (name → document), returns the name of every document after whose
    apply no websecure Ingress holds `/` — each one a moment when the whole site
    404s."""
    state = {n: yaml.safe_load(d) for n, d in live.items()}
    gaps = []
    for text in applied:
        doc = yaml.safe_load(text)
        state[doc["metadata"]["name"]] = doc
        held = any(
            d["metadata"]["annotations"].get("traefik.ingress.kubernetes.io/router.entrypoints") == "websecure"
            and any(p["path"] == "/" for r in d["spec"]["rules"] for p in r["http"]["paths"])
            for d in state.values())
        if not held:
            gaps.append(doc["metadata"]["name"])
    return gaps


def test_the_guard_keeps_the_root_routed_when_the_catch_all_sorts_last():
    """The deploy this guard was written for, replayed against the script's
    own helpers without a cluster: the live https Ingress still holds `/`, and
    the new manifests move `/` to a catch-all whose name sorts after it (it was
    sorinflow-ingress-web then). The rendered order, which is what the deploy
    applied before the guard, leaves `/` unrouted the moment https lands; the
    guard's order never does. Other kinds are left out, a priority that merely
    starts with 1 is not the catch-all, and every Ingress comes out exactly once
    and byte for byte as it went in."""
    http = _ingress_doc("sorinflow-ingress-http", "web", ["/"])
    https_live = _ingress_doc("sorinflow-ingress-https", "websecure", ["/api", "/"])
    https_new = _ingress_doc("sorinflow-ingress-https", "websecure", ["/api", "/health"], priority="10")
    web = _ingress_doc("sorinflow-ingress-web", "websecure", ["/"], priority="1")
    other = "apiVersion: v1\nkind: Service\nmetadata:\n  name: web\n  namespace: sorinflow\n"
    # what kustomize renders: by kind, then by name
    rendered = "---\n".join([other, http, https_new, web])

    before = _docs(_run_deploy_helpers(rendered, 'select_doc "kind: Ingress"'))
    after = _docs(_run_deploy_helpers(rendered, "ingresses_catch_all_first"))

    live = {"sorinflow-ingress-http": http, "sorinflow-ingress-https": https_live}
    assert _root_unrouted_while_applying(live, before) == ["sorinflow-ingress-https"], \
        "the replay no longer reproduces the gap it exists to rule out"
    assert after == [web, http, https_new]
    assert _root_unrouted_while_applying(live, after) == []


def test_without_a_catch_all_the_guard_changes_nothing():
    """No Ingress at router.priority "1": the Ingresses go out exactly as
    rendered — the guard never drops or reorders anything it was not written
    for."""
    http = _ingress_doc("sorinflow-ingress-http", "web", ["/"])
    https = _ingress_doc("sorinflow-ingress-https", "websecure", ["/"], priority="100")
    rendered = "---\n".join([http, https])
    assert _docs(_run_deploy_helpers(rendered, "ingresses_catch_all_first")) == [http, https]
