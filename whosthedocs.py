#!/usr/bin/env python3
"""List Jupyter-ecosystem GitHub repos, their Read the Docs projects and maintainers.

Data sources (all public APIs):
  * GitHub REST API   - org repo listings, README, CODEOWNERS / MAINTAINERS files,
                        contributors, pyproject.toml
  * Read the Docs v3  - GET /api/v3/projects/<slug>/ (no auth needed): verifies that a
                        slug really builds a given repo, and lists the RTD project users.

Auth: GITHUB_TOKEN / GH_TOKEN env var, else `gh auth token`. Unauthenticated works for
small runs only (60 req/h).

Usage:  ./whosthedocs.py [--manual manual.toml] [--out data] [--refresh] [--only owner/repo ...]
Outputs: data/repos.json (everything), data/repos.csv, REPOS.md (human table).
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
GH = "https://api.github.com"
RTD = "https://readthedocs.org/api/v3/projects"
BOT_RE = re.compile(r"(\[bot\]$|^dependabot|^pre-commit-ci|^meeseeksmachine|^github-actions|"
                    r"^jupyterlab-bot|^renovate|^codecov|^allcontributors|^web-flow$|-bot$|^jupyter-?automation)", re.I)
RTD_URL_RE = re.compile(r"https?://([a-z0-9][a-z0-9-]*?)(?:\.[a-z]{2}(?:[-_][a-z]{2})?)?\.readthedocs\.(?:io|org)", re.I)
RTD_PROJECT_RE = re.compile(r"readthedocs\.(?:org|com)/projects/([a-z0-9-]+)", re.I)
HANDLE_RE = re.compile(r"(?<![\w/.])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))(?![\w/-]*/)")

args: argparse.Namespace
_token: str | None = None
CACHE: Path


def token() -> str | None:
    global _token
    if _token is None:
        _token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
        if not _token:
            try:
                _token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True).stdout.strip()
            except FileNotFoundError:
                pass
    return _token or None


def http(url: str, accept: str = "application/vnd.github+json", auth: bool = True):
    """GET with disk cache (24h unless --refresh). Returns (status, parsed_json_or_text)."""
    key = CACHE / (hashlib.sha1((url + accept).encode()).hexdigest() + ".json")
    if key.exists() and not args.refresh and time.time() - key.stat().st_mtime < 86400:
        d = json.loads(key.read_text())
        return d["status"], d["body"]
    headers = {"Accept": accept, "User-Agent": "whosthedocs-script"}
    if auth and token() and url.startswith(GH):
        headers["Authorization"] = f"Bearer {token()}"
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                raw, status = r.read().decode("utf-8", "replace"), r.status
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read().decode("utf-8", "replace")
            if status in (403, 429) and e.headers.get("retry-after"):
                time.sleep(min(int(e.headers["retry-after"]), 60)); continue
            if status in (502, 503, 504): time.sleep(2 ** attempt); continue
        except (urllib.error.URLError, TimeoutError):
            time.sleep(2 ** attempt); continue
        break
    else:
        return 0, None
    try:
        body = json.loads(raw) if "json" in accept else raw
    except json.JSONDecodeError:
        body = raw
    if status in (200, 404, 204):  # 202 (stats computing) and errors are not cached
        key.write_text(json.dumps({"status": status, "body": body}))
    return status, body


def gh_paged(path: str, limit: int = 1000) -> list:
    out, page = [], 1
    while len(out) < limit:
        sep = "&" if "?" in path else "?"
        st, body = http(f"{GH}{path}{sep}per_page=100&page={page}")
        if st != 200 or not isinstance(body, list):
            if st not in (200, 404, 409):
                print(f"warn: {path} -> {st}", file=sys.stderr)
            break
        out += body
        if len(body) < 100: break
        page += 1
    return out


def gh_file(repo: str, path: str) -> str | None:
    st, body = http(f"{GH}/repos/{repo}/contents/{path}")
    if st == 200 and isinstance(body, dict) and body.get("encoding") == "base64":
        return base64.b64decode(body["content"]).decode("utf-8", "replace")
    return None


def is_bot(login: str) -> bool:
    return bool(BOT_RE.search(login))


# ---------------------------------------------------------------- Read the Docs
def rtd_project(slug: str) -> dict | None:
    st, body = http(f"{RTD}/{slug}/", accept="application/json", auth=False)
    return body if st == 200 and isinstance(body, dict) else None


def norm_repo_url(u: str | None) -> str:
    u = (u or "").lower().rstrip("/")
    u = re.sub(r"\.git$", "", u)
    u = re.sub(r"^(https?://|git@|ssh://git@)(www\.)?github\.com[/:]", "", u)
    return u


def find_rtd(repo: dict, readme: str, rootfiles: set[str], overrides: dict) -> dict:
    full = repo["full_name"]
    texts = [repo.get("homepage") or "", repo.get("description") or "", readme]
    cands: dict[str, str] = {}  # slug -> how found
    for t in texts:
        for m in RTD_URL_RE.finditer(t):
            cands.setdefault(m.group(1).lower(), "link")
        for m in RTD_PROJECT_RE.finditer(t):
            cands.setdefault(m.group(1).lower(), "link")
    has_cfg = bool(rootfiles & {".readthedocs.yaml", ".readthedocs.yml"})
    for guess in (repo["name"].lower(), repo["name"].lower().replace("_", "-"),
                  f"{repo['owner']['login']}-{repo['name']}".lower()):
        cands.setdefault(guess, "name-guess")
    for s in overrides.get(full, []):
        cands[s] = "manual"
    verified, mentioned_only = [], []
    for slug, how in cands.items():
        p = rtd_project(slug)
        if not p:
            if how in ("link", "manual"): mentioned_only.append(slug)
            continue
        match = norm_repo_url((p.get("repository") or {}).get("url")) == full.lower()
        if match or how == "manual":
            verified.append({"slug": slug, "url": p["urls"]["documentation"], "found_by": how,
                             "rtd_home": p["urls"]["home"], "subproject_of": p.get("subproject_of"),
                             "translation_of": p.get("translation_of"),
                             "rtd_users": [u["username"] for u in p.get("users", [])]})
        elif how == "link":
            mentioned_only.append(f"{slug} (builds {(p.get('repository') or {}).get('url')})")
    return {"has_readthedocs_config": has_cfg, "projects": verified, "mentioned_not_matching": mentioned_only}


# ---------------------------------------------------------------- maintainers
def parse_codeowners(text: str) -> list[str]:
    logins = []
    for line in text.splitlines():
        line = line.split("#")[0]
        for m in HANDLE_RE.finditer(line):
            logins.append(m.group(1))
    return logins


def parse_maintainers_file(text: str) -> list[str]:
    """GitHub logins from `@login` mentions or github.com/<login> links."""
    pat = r"github\.com/([A-Za-z0-9-]+)(?=[)\s,\]]|$)|(?<![\w/.])@([A-Za-z0-9-]+)"
    return [m.group(1) or m.group(2) for m in re.finditer(pat, text)]


def find_maintainers(repo: dict, rootfiles: dict[str, str], rtd_users: list[str], cfg: dict) -> dict:
    full, src = repo["full_name"], {}
    ignore = {x.lower() for x in cfg.get("maintainers_ignore", {}).get("logins", [])}
    owner_org = repo["owner"]["login"].lower()

    def add(kind, logins):
        for l in logins:
            if l.lower() in ignore or is_bot(l) or l.lower() == owner_org: continue
            if "/" in l: continue
            src.setdefault(kind, [])
            if l not in src[kind]: src[kind].append(l)

    for path in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
        t = gh_file(full, path)
        if t: add("codeowners", parse_codeowners(t)); break
    for name in ("MAINTAINERS", "MAINTAINERS.md", "MAINTAINERS.txt", "OWNERS", "OWNERS.md"):
        if name in rootfiles:
            t = gh_file(full, name)
            if t: add("maintainers_file", parse_maintainers_file(t)); break
    if cfg_extra := cfg.get("maintainers_extra", {}).get(full):
        add("manual", cfg_extra)
    if not repo.get("archived") and repo.get("size", 1) > 0:
        contribs = gh_paged(f"/repos/{full}/contributors", limit=100)
        top = [c["login"] for c in contribs if c["type"] == "User" and not is_bot(c["login"])
               and c["contributions"] >= cfg["settings"]["min_contributions"]]
        add("top_contributors", top[: cfg["settings"]["max_inferred"]])
    if rtd_users: add("rtd_users", rtd_users)
    declared = [l for k in ("manual", "codeowners", "maintainers_file") for l in src.get(k, [])]
    declared = list(dict.fromkeys(declared))
    if declared:
        best, basis = declared, "declared"
    elif src.get("top_contributors"):
        best, basis = src["top_contributors"], "inferred:top_contributors"
    elif src.get("rtd_users"):
        best, basis = src["rtd_users"], "inferred:rtd_users"
    else:
        best, basis = [], "none"
    return {"maintainers": best, "basis": basis, "sources": src}


# ---------------------------------------------------------------- driver
def process(repo: dict, cfg: dict) -> dict:
    full = repo["full_name"]
    try:
        st, listing = http(f"{GH}/repos/{full}/contents/")
        rootfiles = {f["name"]: f["type"] for f in listing} if st == 200 and isinstance(listing, list) else {}
        st, readme = http(f"{GH}/repos/{full}/readme", accept="application/vnd.github.raw+json")
        readme = readme if st == 200 and isinstance(readme, str) else ""
        rtd = find_rtd(repo, readme, set(rootfiles), cfg.get("rtd_overrides", {}))
        users = sorted({u for p in rtd["projects"] for u in p["rtd_users"]})
        m = find_maintainers(repo, rootfiles, users, cfg)
        return {"full_name": full, "org": repo["owner"]["login"], "url": repo["html_url"],
                "description": repo.get("description"), "homepage": repo.get("homepage") or None,
                "language": repo.get("language"), "archived": repo["archived"], "fork": repo["fork"],
                "stars": repo["stargazers_count"], "pushed_at": repo["pushed_at"],
                "default_branch": repo["default_branch"], "readthedocs": rtd, **m}
    except Exception as e:  # keep going; report at the end
        print(f"error on {full}: {e!r}", file=sys.stderr)
        return {"full_name": full, "error": repr(e)}


def write_outputs(rows: list[dict], orgs: dict, out: Path):
    out.mkdir(exist_ok=True)
    (out / "repos.json").write_text(json.dumps({"generated": time.strftime("%Y-%m-%d"), "orgs": orgs,
                                                  "repos": rows}, indent=1))
    with open(out / "repos.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["repo", "archived", "stars", "rtd_slugs", "rtd_urls", "maintainers", "maintainers_basis"])
        for r in rows:
            p = r["readthedocs"]["projects"]
            w.writerow([r["full_name"], r["archived"], r["stars"], " ".join(x["slug"] for x in p),
                        " ".join(x["url"] for x in p), " ".join(r["maintainers"]), r["basis"]])
    lines = ["# Jupyter repos, docs and maintainers", "",
             f"_Generated {time.strftime('%Y-%m-%d')} by `whosthedocs.py`. Maintainers marked * are inferred "
             "(top contributors / RTD users), not declared in CODEOWNERS/MAINTAINERS._", ""]
    for org in sorted({r["org"] for r in rows}, key=str.lower):
        orows = [r for r in rows if r["org"] == org]
        nd = sum(bool(r["readthedocs"]["projects"]) for r in orows)
        lines += [f"## {org} ({len(orows)} repos, {nd} with RTD)", "",
                  "| repo | docs | maintainers |", "|---|---|---|"]
        for r in sorted(orows, key=lambda r: r["full_name"].lower()):
            docs = ", ".join(f"[{p['slug']}]({p['url']})" for p in r["readthedocs"]["projects"]) or ""
            mt = ", ".join(f"@{m}" for m in r["maintainers"])
            if mt and r["basis"].startswith("inferred"): mt += " *"
            name = r["full_name"].split("/")[1] + (" 🗄" if r["archived"] else "")
            lines.append(f"| [{name}]({r['url']}) | {docs} | {mt} |")
        lines.append("")
    (ROOT / "REPOS.md").write_text("\n".join(lines))


def main():
    global args, CACHE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manual", default=str(ROOT / "manual.toml"))
    ap.add_argument("--out", default=str(ROOT / "data"))
    ap.add_argument("--refresh", action="store_true", help="ignore the 24h disk cache")
    ap.add_argument("--only", nargs="*", help="restrict to these owner/repo (debugging)")
    ap.add_argument("--jobs", type=int, default=8)
    args = ap.parse_args()
    CACHE = ROOT / ".cache"; CACHE.mkdir(exist_ok=True)
    cfg = tomllib.loads(Path(args.manual).read_text())
    s = cfg["settings"]
    repos: dict[str, dict] = {}
    orgs = {}
    for org in s["orgs"]:
        lst = gh_paged(f"/orgs/{org}/repos?type=public", limit=2000)
        print(f"{org}: {len(lst)} repos", file=sys.stderr)
        for r in lst: repos[r["full_name"].lower()] = r
        members = [m["login"] for m in gh_paged(f"/orgs/{org}/public_members")]
        orgs[org] = {"public_members": members}
    for full in s.get("extra_repos", []):
        if full.lower() in repos: continue
        st, r = http(f"{GH}/repos/{full}")
        if st == 200: repos[full.lower()] = r
        else: print(f"warn: extra repo {full} -> {st}", file=sys.stderr)
    todo = [r for k, r in repos.items()
            if (s["include_forks"] or not r["fork"]) and (s["include_archived"] or not r["archived"])
            and k not in {x.lower() for x in s.get("exclude_repos", [])}
            and (not args.only or r["full_name"] in args.only)]
    print(f"processing {len(todo)} repos", file=sys.stderr)
    with ThreadPoolExecutor(args.jobs) as ex:
        rows = list(ex.map(lambda r: process(r, cfg), todo))
    bad = [r for r in rows if "error" in r]
    rows = [r for r in rows if "error" not in r]
    write_outputs(rows, orgs, Path(args.out))
    n = sum(bool(r["readthedocs"]["projects"]) for r in rows)
    print(f"done: {len(rows)} repos, {n} with RTD, {len(bad)} errors", file=sys.stderr)


if __name__ == "__main__":
    main()
