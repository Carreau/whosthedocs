#!/usr/bin/env python3
"""Inventory of the Read the Docs projects and domains the Jupyter org is (more or less) expected
to manage, and who to contact to get admin access on each.

Uses only public, unauthenticated sources (no GitHub API needed):
  * RTD API v3   /api/v3/projects/<slug>/         repo URL, canonical docs URL, admins ("users"),
                                                  translation_of / subproject_of
                 /api/v3/projects/<slug>/builds/  date of the last build (is it still alive?)
  * RTD profiles app.readthedocs.org/profiles/<user>/  every project a user administers: we spider
                                                  admins -> their projects -> those admins -> ...
  * RTD tags     app.readthedocs.org/projects/tags/<tag>/  extra candidates (e.g. "jupyter")
  * crt.sh       certificate-transparency logs: every hostname ever issued under our apex domains
  * dns.google   DNS-over-HTTPS: which of those hostnames CNAME to Read the Docs
  * HTTP HEAD    Read the Docs answers with `x-rtd-project`, telling which project serves a domain

A project is "in scope" when its repository is in one of the orgs / extra_repos of manual.toml,
its docs are served from one of the apex domains, it is listed in [rtd_overrides], or it is a
translation/subproject of an in-scope project. Everything else found while spidering is ignored.

Usage:  ./rtd_inventory.py [--manual manual.toml] [--refresh]
Outputs: data/rtd.json, RTD.md

Read the Docs rate-limits anonymous clients hard (~20 req/min). The first full run takes a
while; responses are cached (--ttl-days, default 7) in .cache/rtd, so interrupted runs resume
where they stopped. In CI, .github/workflows/rtd-inventory.yml runs hourly with --budget 180
(~12 min at the default 15 req/min); after 3 HTTP 429s a budgeted run stops making new requests.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
API = "https://readthedocs.org/api/v3/projects"
APP = "https://app.readthedocs.org"
PROJ_HREF = re.compile(r'href="/projects/([a-z0-9-]+)/"')
USER_HREF = re.compile(r'href="/profiles/([^/"]+)/"')
# slugs containing these are checked through the API even when the repo is elsewhere (translations...)
SLUG_HINTS = ("jupyter", "ipython", "ipywidget", "ipykernel", "nbconvert", "nbformat", "nbclient",
              "voila", "xeus", "binder", "traitlets", "notebook")
DEFAULT_SEEDS = ["jupyter", "ipython", "jupyterhub", "jupyterlab", "jupyter-notebook", "ipywidgets",
                 "jupyter-server", "jupyter-client", "nbconvert", "nbformat", "ipykernel"]

args: argparse.Namespace
CACHE: Path
_throttle_lock = threading.Lock()
_last_api_call = [0.0]
# Seconds between two Read the Docs requests (overridden by --interval). RTD tolerates roughly
# 20 req/min from anonymous clients; we default to 15/min and slow down further on any 429.
API_MIN_INTERVAL = 4.0
TOO_MANY: list[str] = []  # 429 responses seen this run
FAILED: list[str] = []
DEFERRED: list[str] = []  # uncached RTD URLs skipped because the --budget was spent
_budget_lock = threading.Lock()


def rtd_host(url: str) -> bool:
    return url.startswith((API, APP)) or ".readthedocs.io/" in url


def throttle(url: str):
    if not rtd_host(url): return
    with _throttle_lock:
        wait = _last_api_call[0] + args.interval - time.time()
        if wait > 0: time.sleep(wait)
        _last_api_call[0] = time.time()


def fetch(url: str, method: str = "GET", ttl: float | None = None):
    """Cached HTTP. Returns (status, body_text, headers_dict). HEAD does not follow redirects.
    Status -1 means "deferred": not in cache and the --budget of RTD requests is spent."""
    ttl = ttl if ttl is not None else args.ttl_days * 86400
    key = CACHE / (hashlib.sha1(f"{method} {url}".encode()).hexdigest() + ".json")
    if key.exists() and not args.refresh and time.time() - key.stat().st_mtime < ttl:
        d = json.loads(key.read_text())
        return d["status"], d["body"], d["headers"]
    if rtd_host(url) and args.budget is not None:
        with _budget_lock:
            if args.budget <= 0:
                DEFERRED.append(url)
                return -1, "", {}
            args.budget -= 1

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(*( [NoRedirect] if method == "HEAD" else []))
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "whosthedocs-inventory"})
    status, body, headers = 0, "", {}
    for attempt in range(1 if method == "HEAD" else 8):
        throttle(url)
        try:
            with opener.open(req, timeout=15 if method == "HEAD" else 40) as r:
                status, headers = r.status, dict(r.headers)
                body = r.read().decode("utf-8", "replace") if method != "HEAD" else ""
        except urllib.error.HTTPError as e:
            status, headers = e.code, dict(e.headers or {})
            body = e.read().decode("utf-8", "replace") if method != "HEAD" else ""
            if status == 429:
                delay = int(headers.get("Retry-After") or 0) or 20 * (attempt + 1)
                print(f"  429 on {url}, sleeping {delay}s", file=sys.stderr)
                if rtd_host(url):
                    with _budget_lock:
                        TOO_MANY.append(url)
                        args.interval = min(args.interval * 1.5, 30)  # be nicer for the rest of the run
                        if len(TOO_MANY) >= 3 and args.budget is not None and args.budget > 0:
                            print("  repeated 429s: no new requests this run", file=sys.stderr)
                            args.budget = 0
                if rtd_host(url):
                    with _throttle_lock:  # block every API caller, not just this thread
                        time.sleep(delay)
                else:
                    time.sleep(delay)
                continue
            if status >= 500 and attempt < 3:
                time.sleep(2 ** attempt * 3); continue
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            status, body = 0, repr(e)
            time.sleep(2 ** attempt); continue
        break
    headers = {k.lower(): v for k, v in headers.items() if k.lower() not in ("set-cookie", "cookie")}
    if method != "HEAD" and (status == 0 or status == 429 or status >= 500):
        FAILED.append(f"{status} {url}")
    if status and (method == "HEAD" or (status < 500 and status != 429)):
        key.write_text(json.dumps({"status": status, "body": body, "headers": headers}))
    return status, body, headers


def getjson(url: str):
    st, body, _ = fetch(url)
    try:
        return st, json.loads(body)
    except json.JSONDecodeError:
        return st, None


ORG_ALIASES: dict[str, str] = {}  # renamed GitHub orgs, old -> new (from manual.toml [rtd].org_aliases)


def norm_repo(u: str | None) -> str:
    u = (u or "").strip().lower().rstrip("/")
    u = re.sub(r"\.git$", "", u)
    u = re.sub(r"^(https?://|git@|ssh://git@)(www\.)?github\.com[/:]", "", u)
    owner, _, rest = u.partition("/")
    return f"{ORG_ALIASES.get(owner, owner)}/{rest}" if rest else u


def host_of(url: str | None) -> str:
    return urllib.parse.urlparse(url or "").hostname or ""


# ------------------------------------------------------------------ RTD
def project(slug: str) -> dict | None:
    st, d = getjson(f"{API}/{slug}/")
    if st == -1: return {"_pending": True}
    return d if st == 200 and isinstance(d, dict) and "slug" in d else None




GH_LINK = re.compile(r"github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)")


def docs_site(slug: str) -> dict | None:
    """Fetch the built docs (CDN-served, not rate limited like the RTD app) and collect the GitHub
    repos they link to, plus the host they are finally served from. None if nothing is published."""
    st, body, h = fetch(f"https://{slug}.readthedocs.io/")
    if st == -1: return {"pending": True, "repos": [], "host": ""}
    if st != 200: return None
    return {"repos": sorted({f"{o}/{r}".lower().removesuffix(".git") for o, r in GH_LINK.findall(body)}),
            "host": h.get("x-rtd-domain") or ""}


def last_build(slug: str) -> dict | None:
    st, d = getjson(f"{API}/{slug}/builds/?limit=1")
    if st == -1: return {"pending": True}
    if st == 200 and d and d.get("results"):
        b = d["results"][0]
        return {"date": (b.get("finished") or b.get("created") or "")[:10], "success": b.get("success"),
                "count": d.get("count")}
    return None


def html_pages(url: str, rx: re.Pattern, max_pages: int = 30) -> set[str]:
    out: set[str] = set()
    for page in range(1, max_pages + 1):
        st, body, _ = fetch(f"{url}?page={page}" if page > 1 else url)
        if st != 200: break
        found = set(rx.findall(body))
        if not found - out: break
        out |= found
        if f"page={page + 1}" not in body: break
    return out


def user_projects(user: str) -> set[str]:
    return html_pages(f"{APP}/profiles/{urllib.parse.quote(user)}/", PROJ_HREF)


def tag_projects(tag: str) -> set[str]:
    return html_pages(f"{APP}/projects/tags/{urllib.parse.quote(tag)}/", PROJ_HREF, max_pages=60)


# ------------------------------------------------------------------ domains
def ct_hostnames(apex: str) -> set[str]:
    st, body, _ = fetch(f"https://crt.sh/?q={urllib.parse.quote('%.' + apex)}&output=json",
                        ttl=max(30, args.ttl_days) * 86400)
    names = {apex}
    if st != 200:
        print(f"warn: crt.sh {apex} -> {st} (rerun later, crt.sh is flaky)", file=sys.stderr)
        return names
    for row in json.loads(body):
        for n in row.get("name_value", "").split("\n"):
            n = n.strip().lower().lstrip("*.")
            if n == apex or n.endswith("." + apex):
                names.add(n)
    return names


def cname_chain(host: str) -> list[str] | None:
    """CNAME targets of host; None if the name does not resolve at all."""
    st, d = getjson(f"https://dns.google/resolve?name={host}&type=A")
    if st != 200 or not d or not d.get("Answer"): return None
    return [a["data"].rstrip(".").lower() for a in d["Answer"] if a.get("type") == 5]


def is_rtd_target(chain: list[str]) -> bool:
    return any(c.endswith(("readthedocs.io", "readthedocs.org", "readthedocs-hosted.com", "rtd.io"))
               for c in chain)


def rtd_serves(host: str) -> dict:
    st, _, h = fetch(f"https://{host}/", method="HEAD")
    return {"status": st, "project": h.get("x-rtd-project") or None, "is_rtd": "x-rtd-domain" in h,
            "method": h.get("x-rtd-project-method"), "location": h.get("location")}


# ------------------------------------------------------------------ main
def main():
    global args, CACHE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manual", default=str(ROOT / "manual.toml"))
    ap.add_argument("--out", default=str(ROOT / "data"))
    ap.add_argument("--refresh", action="store_true", help="ignore the disk cache")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--budget", type=int, default=None,
                    help="max uncached Read the Docs requests this run (for small hourly CI runs); "
                         "the rest is deferred to the next run thanks to the cache")
    ap.add_argument("--interval", type=float, default=API_MIN_INTERVAL,
                    help="seconds between two Read the Docs requests (grows automatically on 429)")
    ap.add_argument("--ttl-days", type=float, default=7, help="how long cached responses stay fresh")
    ap.add_argument("--rounds", type=int, default=3,
                    help="spider depth: admins of in-scope projects -> their other projects -> ...")
    args = ap.parse_args()
    CACHE = ROOT / ".cache" / "rtd"; CACHE.mkdir(parents=True, exist_ok=True)
    cfg = tomllib.loads(Path(args.manual).read_text())
    s, r = cfg["settings"], cfg.get("rtd", {})
    ORG_ALIASES.update({k.lower(): v.lower() for k, v in r.get("org_aliases", {}).items()})
    orgs = {o.lower() for o in s["orgs"]}
    extra = {x.lower() for x in s.get("extra_repos", [])}
    apexes = [a.lower() for a in r.get("apex_domains", [])]
    ignore = set(r.get("ignore_slugs", []))
    forced = {slug for slugs in cfg.get("rtd_overrides", {}).values() for slug in slugs} | set(r.get("extra_slugs", []))
    pool = ThreadPoolExecutor(args.jobs)

    # 1. domains: CT logs -> DNS -> which RTD project serves them
    hosts = sorted(set().union(*pool.map(ct_hostnames, apexes))) if apexes else []
    print(f"{len(hosts)} hostnames under {apexes}", file=sys.stderr)
    chains = dict(zip(hosts, pool.map(cname_chain, hosts)))
    live = [h for h in hosts if chains[h] is not None]
    # HEAD every live host: some RTD domains are A records (e.g. behind Cloudflare), not CNAMEs
    served = dict(zip(live, pool.map(rtd_serves, live)))
    rtd_hosts = [h for h in live if is_rtd_target(chains[h]) or served[h]["is_rtd"]]
    domains = [{"host": h, "cname": chains[h], **served[h]} for h in rtd_hosts]
    print(f"{len(rtd_hosts)} of them point at Read the Docs", file=sys.stderr)

    # 2. spider projects <-> admins
    def in_scope(p: dict, known: dict) -> str | None:
        repo = norm_repo((p.get("repository") or {}).get("url"))
        if p["slug"] in forced: return "manual"
        if repo in extra or repo.split("/")[0] in orgs: return f"repo:{repo}"
        dh = host_of(p["urls"]["documentation"])
        if any(dh == a or dh.endswith("." + a) for a in apexes): return f"domain:{dh}"
        for rel in ("translation_of", "subproject_of"):
            parent = (p.get(rel) or {}).get("slug") if isinstance(p.get(rel), dict) else None
            if parent and parent in known: return f"{rel}:{parent}"
        return None

    candidates = set(DEFAULT_SEEDS) | set(r.get("seed_slugs", [])) | forced
    candidates |= {d["project"] for d in domains if d["project"]}
    for tag in r.get("tags", []):
        candidates |= tag_projects(tag)
    seen: set[str] = set()
    users_done: set[str] = set()
    kept: dict[str, dict] = {}
    rejected: dict[str, str] = {}
    pending: set[str] = set()
    rnd = 0
    while candidates - seen and rnd < args.rounds:
        rnd += 1
        batch = sorted(candidates - seen - ignore); seen |= candidates
        print(f"round {rnd}: {len(batch)} candidate projects", file=sys.stderr)
        # cheap pre-filter on the built docs, then the (rate-limited) API only for plausible ones
        pages = dict(zip(batch, pool.map(docs_site, batch)))
        def plausible(sl):
            if sl in forced or any(k in sl for k in SLUG_HINTS): return True
            pg = pages[sl]
            if pg is None or pg.get("pending"): return False
            if not pg["repos"]: return True  # docs link no repo at all: can't tell, ask the API
            dh = pg["host"]
            return (any(norm_repo(r) in extra or norm_repo(r).split("/")[0] in orgs for r in pg["repos"])
                    or any(dh == a or dh.endswith("." + a) for a in apexes))
        for sl in batch:
            if (pages[sl] or {}).get("pending"):
                pending.add(sl)  # not decided yet: next run
            elif not plausible(sl):
                rejected[sl] = ("pre-filter: no docs published" if pages[sl] is None else
                                "pre-filter: docs link " + ", ".join(pages[sl]["repos"][:3]))
        todo = [sl for sl in batch if plausible(sl)]
        print(f"  {len(todo)} plausible after HTML pre-filter", file=sys.stderr)
        projs = {}
        for sl, p in zip(todo, pool.map(project, todo)):
            if p and p.get("_pending"): pending.add(sl)
            elif p: projs[sl] = p
        # translations/subprojects can reference each other: resolve to a fixpoint
        changed = True
        while changed:
            changed = False
            for sl, p in projs.items():
                if sl in kept: continue
                why = in_scope(p, kept)
                if why:
                    kept[sl] = {**p, "_why": why}; changed = True
        for sl, p in projs.items():
            if sl not in kept:
                rejected[sl] = (p.get("repository") or {}).get("url") or ""
        new_users = sorted({u["username"] for sl in kept for u in kept[sl].get("users", [])} - users_done)
        print(f"  kept {len(kept)} so far; spidering {len(new_users)} new admins", file=sys.stderr)
        users_done |= set(new_users)
        if rnd >= args.rounds: break
        for found in pool.map(user_projects, new_users):
            candidates |= found
    # rejected projects may have become in scope via a translation discovered later
    for sl in [sl for sl in rejected if any(k in sl for k in SLUG_HINTS)]:
        p = project(sl)
        if p and not p.get("_pending") and (why := in_scope(p, kept)):
            kept[sl] = {**p, "_why": why}; del rejected[sl]

    # 3. assemble
    builds = dict(zip(kept, pool.map(last_build, list(kept))))
    by_project_host: dict[str, list[str]] = {}
    for d in domains:
        if d["project"]: by_project_host.setdefault(d["project"], []).append(d["host"])
    rows = []
    for sl, p in sorted(kept.items()):
        rel = lambda k: (p.get(k) or {}).get("slug") if isinstance(p.get(k), dict) else None
        rows.append({
            "slug": sl, "name": p.get("name"), "why": p["_why"],
            "repo": (p.get("repository") or {}).get("url"),
            "docs_url": p["urls"]["documentation"], "canonical_host": host_of(p["urls"]["documentation"]),
            "custom_domains_seen": sorted(set(by_project_host.get(sl, []))),
            "translation_of": rel("translation_of"), "subproject_of": rel("subproject_of"),
            "language": (p.get("language") or {}).get("code"),
            "created": (p.get("created") or "")[:10], "modified": (p.get("modified") or "")[:10],
            "last_build": builds.get(sl), "admins": sorted(u["username"] for u in p.get("users", [])),
            "rtd_home": p["urls"]["home"],
        })
    dangling = [d for d in domains if not d["project"]]
    out = Path(args.out); out.mkdir(exist_ok=True)
    (out / "rtd.json").write_text(json.dumps({"generated": time.strftime("%Y-%m-%d"),
                                              "pending_requests": len(set(DEFERRED)), "projects": rows,
                                              "domains": domains, "rejected": rejected,
                                              "pending_slugs": sorted(pending)}, indent=1))
    write_md(rows, domains, dangling, apexes)
    if FAILED:
        print(f"WARNING: {len(FAILED)} requests failed; rerun to fill the gaps:", *FAILED[:20], sep="\n  ", file=sys.stderr)
    if DEFERRED:
        print(f"budget spent: {len(set(DEFERRED))} RTD requests deferred to the next run", file=sys.stderr)
    print(f"done: {len(rows)} in-scope projects, {len(domains)} RTD domains "
          f"({len(dangling)} not served by any project), {len(rejected)} out-of-scope projects ignored",
          file=sys.stderr)


def write_md(rows, domains, dangling, apexes):
    admin_count = Counter(a for r in rows for a in r["admins"])
    L = ["# Read the Docs inventory", "",
         f"_Generated {time.strftime('%Y-%m-%d')} by `rtd_inventory.py` from public RTD data, "
         f"certificate-transparency logs and DNS. Raw data: `data/rtd.json`._", "",
         *([f"**Partial crawl:** {len(set(DEFERRED))} Read the Docs requests are still pending; "
            "the hourly job will keep filling this in.", ""] if DEFERRED else []),
         "## Who to ask", "",
         "RTD admins ranked by how many in-scope projects they can administer "
         "(RTD usernames, not necessarily GitHub logins). Any admin can add new admins.", "",
         "| RTD user | # projects | projects |", "|---|---|---|"]
    for u, n in admin_count.most_common():
        projs = ", ".join(r["slug"] for r in rows if u in r["admins"])
        L.append(f"| [{u}]({APP}/profiles/{u}/) | {n} | {projs} |")
    single = [r for r in rows if len(r["admins"]) == 1]
    L += ["", f"## Projects with a single admin ({len(single)})", "",
          ", ".join(f"`{r['slug']}` ({r['admins'][0]})" for r in single) or "none", ""]
    L += [f"## Projects ({len(rows)})", "",
          "| project | docs | repo | admins | last build | in scope because |", "|---|---|---|---|---|---|"]
    for r in rows:
        lb = r["last_build"] or {}
        build = ("pending" if lb.get("pending") else
                 f"{lb.get('date', '')}{'' if lb.get('success', True) else ' ✗'}" if lb else "never")
        rel = f" (tr. of {r['translation_of']})" if r["translation_of"] else (
              f" (sub of {r['subproject_of']})" if r["subproject_of"] else "")
        repo = norm_repo(r["repo"]) if "github.com" in (r["repo"] or "") else (r["repo"] or "")
        L.append(f"| [{r['slug']}]({r['rtd_home']}){rel} | [{r['canonical_host']}]({r['docs_url']}) | {repo} "
                 f"| {', '.join(r['admins'])} | {build} | {r['why']} |")
    L += ["", f"## Domains under {', '.join(apexes)} pointing at Read the Docs ({len(domains)})", "",
          "| host | served by | how |", "|---|---|---|"]
    for d in sorted(domains, key=lambda d: d["host"]):
        L.append(f"| {d['host']} | {d['project'] or '**nothing** (HTTP ' + str(d['status']) + ')'} | {d['method'] or ''} |")
    if dangling:
        L += ["", "**Domains whose DNS points at RTD but no RTD project claims them** — remove the DNS "
              "record or re-attach the domain; an unclaimed CNAME to RTD can be taken over by anyone:", ""]
        L += [f"- {d['host']}" for d in dangling]
    (ROOT / "RTD.md").write_text("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
