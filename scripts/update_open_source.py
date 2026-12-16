"""Collect merged PRs and main-branch commits, build Pages and the README panel."""

import argparse
import base64
import hashlib
import html
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.parser import Parser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import quote

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
USER = "dakjdakd"
SITE = ROOT / "docs"
DATA_FILE = SITE / "open-source-data.json"
OUT = ROOT / "assets" / "open-source-terminal.gif"
CONFIG_FILE = ROOT / "scripts" / "open_source_config.json"
TEMPLATE = ROOT / "scripts" / "open_source_template.html"
TZ = timezone(timedelta(hours=8))
_last_search_request = None


class IncompleteSearchError(RuntimeError):
    """GitHub could not supply the complete set of matching results."""


def api(path, **params):
    global _last_search_request
    # gh is available locally and on GitHub's Ubuntu runners. Argument arrays
    # preserve search phrases without shell quoting or exposing the token.
    command = ["gh", "api", path, "-X", "GET", "-H", "Accept: application/vnd.github+json"]
    full_search = path.startswith("search/") and os.environ.get("FULL_HISTORY", "").lower() == "true"
    if full_search:
        command.append("--include")
    for key, value in params.items():
        command.extend(["-f", f"{key}={value}"])
    for attempt in range(3):
        if path.startswith("search/"):
            # Search has a much smaller budget than the core API. Share pacing
            # across pages, recursive partitions, queries and retries (<10/min).
            now = time.monotonic()
            if _last_search_request is not None:
                time.sleep(max(0, 7 - (now - _last_search_request)))
            _last_search_request = time.monotonic()
        try:
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=90)
        except subprocess.TimeoutExpired:
            if attempt == 2:
                raise
            print(f"GitHub API request timed out; retrying ({attempt + 1}/2)", flush=True)
            time.sleep(20)
            continue
        body = result.stdout
        headers = {}
        if full_search and body.startswith("HTTP/"):
            head, _, body = body.partition("\n\n")
            headers = Parser().parsestr(head.partition("\n")[2])
        if result.returncode == 0:
            return json.loads(body)
        status = re.search(r"HTTP (\d+)", result.stderr)
        code = int(status[1]) if status else 0
        error = HTTPError(path, code, result.stderr.strip(), headers, None)
        if rate_limited(error):
            # Resume this page after GitHub's cooldown during the daily scan.
            # Incremental ticks and long lockouts can wait for a later run.
            if not full_search or attempt == 2:
                raise error
            delay = max(60 * 2**attempt, int(headers.get("Retry-After", 0)))
            if headers.get("X-RateLimit-Remaining") == "0":
                delay = max(delay, int(headers.get("X-RateLimit-Reset", 0)) - int(time.time()) + 1)
            if delay > 300:
                raise error
            print(f"Search rate limited; retrying this page in {delay}s ({attempt + 1}/2)", flush=True)
            time.sleep(delay)
            continue
        if code not in (403, 429, 500, 502, 503, 504) or attempt == 2:
            raise error
        print(f"GitHub API returned HTTP {code}; retrying ({attempt + 1}/2)", flush=True)
        time.sleep(20)


def search(kind, query, start=None, end=None, *, date_field=None):
    def fetch(search_query, field, page=1, per_page=100):
        for attempt in range(3):
            response = api(f"search/{kind}", q=search_query, per_page=per_page, page=page,
                           sort=field, order="asc")
            if not response.get("incomplete_results"):
                return response
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
        raise IncompleteSearchError(f"GitHub {kind} search is incomplete; keeping the previous panel")

    results = []
    pending = [(query, start, end, date_field or ("committer-date" if kind == "commits" else "created"))]
    while pending:
        query, start, end, field = pending.pop()
        search_query = query
        if start or end:
            period = f"{start}..{end}" if start and end else f">={start}" if start else f"<={end}"
            search_query += f" {field}:{period}"
        print(f"Searching {kind}: {search_query}", flush=True)
        response = fetch(search_query, field)
        count = response["total_count"]
        if count <= 1000:
            for page in range(1, (count + 99) // 100 + 1):
                if page > 1:
                    response = fetch(search_query, field, page)
                if len(response["items"]) < min(100, count - (page - 1) * 100):
                    raise IncompleteSearchError(f"GitHub {kind} search changed during pagination")
                results.extend(response["items"])
            continue
        if start and start == end:
            if field == "committer-date":
                pending.append((search_query, None, None, "author-date"))
                continue
            raise IncompleteSearchError(f"GitHub {kind} search exceeds 1,000 results at one {field} timestamp")

        # The 1,000th result is the last accessible one. All earlier seconds
        # fit in one query, even if years of results cluster around one date.
        boundary = fetch(search_query, field, page=1000, per_page=1)
        if not response["items"] or not boundary["items"]:
            raise IncompleteSearchError(f"GitHub {kind} search changed during partitioning")
        dates = [item["commit"][field.split("-")[0]]["date"] if kind == "commits" else item["created_at"]
                 for item in (response["items"][0], boundary["items"][0])]
        first, pivot = [datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
                        .replace(microsecond=0) for value in dates]
        first_stamp = first.strftime("%Y-%m-%dT%H:%M:%SZ")
        stamp = pivot.strftime("%Y-%m-%dT%H:%M:%SZ")
        if first > pivot or (start and first_stamp < start) or (end and stamp > end):
            raise IncompleteSearchError(f"GitHub {kind} search changed during partitioning")
        if first == pivot:
            # Fetch every match at this second, including hits beyond the cap.
            after = (pivot + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if not end or after <= end:
                pending.append((query, after, end, field))
            pending.append((query, stamp, stamp, field))
        else:
            before = (pivot - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            pending.append((query, stamp, end, field))
            pending.append((query, start, before, field))
    return results


def external(repo, config=None):
    config = config or {}
    excluded_owners = {USER.lower(), *(owner.lower() for owner in config.get("excluded_owners", []))}
    excluded_repos = {name.lower() for name in config.get("excluded_repositories", [])}
    return repo.split("/", 1)[0].lower() not in excluded_owners and repo.lower() not in excluded_repos


def normalize(pr, repo=None, config=None):
    repo = repo or pr["repository_url"].split("/repos/", 1)[1]
    merged = pr.get("merged_at") or (pr.get("pull_request") or {}).get("merged_at")
    if not merged or not external(repo, config) or pr.get("base", {}).get("repo", {}).get("private"):
        return None
    return {"repo": repo, "number": pr.get("number") or int(pr["html_url"].rsplit("/", 1)[1]),
            "html_url": pr["html_url"], "title": pr["title"], "merged_at": merged}


def credited(message, emails):
    # Names alone can match a different person; only verified account emails count.
    return any(email.lower() in emails for email in re.findall(
        r"^Co-authored-by:\s*[^\n<>]+<([^\s<>]+)>\s*$", message, re.I | re.M))


def commit_identity(commit):
    author = commit["author"]
    return (commit["message"], author["name"], author["email"].lower(),
            datetime.fromisoformat(author["date"].replace("Z", "+00:00")))


def rate_limited(error):
    return error.code == 429 or (error.code == 403 and "rate limit" in str(error.reason).lower())


def merged_prs(previous, config, previous_commits=(), commit_since=None):
    # Keep verified history even when GitHub Search temporarily misses a result.
    prs = {p["html_url"]: p for p in previous if external(p["repo"], config)}
    search_available = True

    def optional_search(kind, query):
        nonlocal search_available
        if not search_available:
            return None
        try:
            if kind == "commits" and commit_since:
                return search(kind, query, start=commit_since)
            return search(kind, query)
        except (HTTPError, IncompleteSearchError) as error:
            if isinstance(error, HTTPError) and not rate_limited(error):
                raise
            search_available = isinstance(error, IncompleteSearchError)
            reason = f"returned incomplete results ({error})" if search_available else "is rate limited"
            print(f"::warning::GitHub Search {reason}; search discovery is deferred. "
                  "Keeping verified history and continuing other updates.", flush=True)
            if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                with open(summary, "a", encoding="utf-8") as stream:
                    stream.write(f"### Contribution search deferred\n\nGitHub {kind} search {reason}. "
                                 "Verified history is retained. Other verified updates may still be published; "
                                 "this run does not claim complete search results. The next run will retry.\n")
            return None

    print("Collecting authored and pinned merged PRs...", flush=True)
    for item in optional_search("issues", f"is:pr is:merged author:{USER}") or []:
        pr = normalize(item, config=config)
        if pr:
            prs[pr["html_url"]] = {**prs.get(pr["html_url"], {}), **pr}

    for entry in config["included_prs"]:
        if not external(entry["repo"], config):
            continue
        pr = normalize(api(f"repos/{entry['repo']}/pulls/{entry['number']}"), entry["repo"], config)
        if pr:
            prs[pr["html_url"]] = {**prs.get(pr["html_url"], {}), **pr}

    user = api(f"users/{USER}")
    emails = {f"{USER}@users.noreply.github.com", f"{user['id']}+{USER}@users.noreply.github.com"}
    emails.update(email.lower() for email in config.get("verified_emails", []))
    if user.get("email"):
        emails.add(user["email"].lower())
    authored_commits = optional_search("commits", f"author:{USER} -user:{USER}") or []
    commits = {}
    for commit in authored_commits:
        if (commit.get("author") or {}).get("login", "").lower() == USER.lower():
            emails.add(commit["commit"]["author"]["email"].lower())
            repo = commit["repository"]["full_name"]
            if external(repo, config) and not commit["repository"].get("private") and not commit["repository"].get("fork"):
                commits[(repo, commit["sha"])] = commit

    print("Discovering verified co-author commit credits...", flush=True)
    # One username term covers both GitHub noreply email formats and author
    # names. Verify exact email trailers below; search matches alone never count.
    queries = [f'"Co-authored-by" "{USER}" -user:{USER}'] + [
        f'"Co-authored-by" "{email}" -user:{USER}' for email in sorted(emails)
        if USER.lower() not in email.lower()]
    for query in queries:
        for commit in optional_search("commits", query) or []:
            repo = commit["repository"]["full_name"]
            if external(repo, config) and not commit["repository"].get("private") and not commit["repository"].get("fork"):
                if credited(commit["commit"]["message"], emails):
                    commits[(repo, commit["sha"])] = commit

    standalone = {(c["repo"], c["sha"]): c for c in previous_commits if external(c["repo"], config)}
    # Recheck archived commits: a later PR association should replace the commit
    # entry, and temporary Search omissions must not erase verified contributions.
    for key, c in standalone.items():
        commits.setdefault(key, {"sha": c["sha"], "commit": {"message": c["title"],
                            "committer": {"date": c["committed_at"]}}})
    groups = {}
    for (repo, sha), commit in commits.items():
        groups.setdefault(sha, []).append((repo, commit))
    known_repos = {p["repo"] for p in prs.values()} | {c["repo"] for c in standalone.values()}
    repo_info, covered = {}, {}
    source_fingerprints = {}

    def copied_from_project(repo, commit):
        # Imported histories may rewrite SHAs and omit the PR number. A title
        # only selects candidates; exact message + author + time proves a copy.
        title = re.sub(r"\s*\(#\d+\)$", "", commit["commit"]["message"].splitlines()[0])
        sources = [p for p in prs.values() if p["repo"] != repo
                   and re.sub(r"\s*\(#\d+\)$", "", p["title"]) == title]
        direct_repos = {p["repo"] for p in prs.values()}
        sources += [c for c in standalone.values() if c["repo"] != repo
                    and c["repo"] in direct_repos and c["title"] == title]
        if not sources:
            return False
        if "author" not in commit["commit"]:
            commit["commit"] = api(f"repos/{repo}/commits/{commit['sha']}")["commit"]
        identity = commit_identity(commit["commit"])
        for source in sources:
            key = source["html_url"]
            if key not in source_fingerprints:
                upstream = source["repo"]
                if "number" in source:
                    if "merge_commit_fingerprint" not in source:
                        info = api(f"repos/{upstream}/pulls/{source['number']}")
                        merged = api(f"repos/{upstream}/commits/{info['merge_commit_sha']}")["commit"]
                        source["merge_commit_fingerprint"] = {"message": merged["message"], "author": merged["author"]}
                    evidence = [source["merge_commit_fingerprint"]]
                    if identity == commit_identity(evidence[0]):
                        return True
                    for page in range(1, 4):
                        items = api(f"repos/{upstream}/pulls/{source['number']}/commits", per_page=100, page=page)
                        evidence.extend(item["commit"] for item in items)
                        if len(items) < 100:
                            break
                else:
                    evidence = [api(f"repos/{upstream}/commits/{source['sha']}")["commit"]]
                source_fingerprints[key] = {commit_identity(item) for item in evidence}
            if identity in source_fingerprints[key]:
                return True
        return False

    def pr_commit_shas(repo):
        if repo not in covered:
            covered[repo] = set()
            for p in prs.values():
                if p["repo"] != repo:
                    continue
                if "commit_shas" not in p:
                    info = api(f"repos/{repo}/pulls/{p['number']}")
                    shas = {info["merge_commit_sha"]} if info.get("merge_commit_sha") else set()
                    for page in range(1, 4):  # This endpoint exposes at most 250 PR commits.
                        items = api(f"repos/{repo}/pulls/{p['number']}/commits", per_page=100, page=page)
                        shas.update(c["sha"] for c in items)
                        if len(items) < 100:
                            break
                    p["commit_shas"] = sorted(shas)
                covered[repo].update(p["commit_shas"])
        return covered[repo]
    print(f"Checking PR associations for {len(groups)} distinct credited commits...", flush=True)
    for sha, candidates in groups.items():
        if any(sha in p.get("commit_shas", []) for p in prs.values()):
            for repo, _ in candidates:
                standalone.pop((repo, sha), None)
            continue
        # Repository copies contain identical upstream commits. Prefer the verified
        # source so a copied history does not masquerade as another contribution.
        known_sources = [(repo, c) for repo, c in candidates if repo in known_repos]
        for repo, commit in known_sources or candidates:
            number = re.search(r"\(#(\d+)\)\s*$", commit["commit"]["message"].splitlines()[0])
            if number and f"https://github.com/{repo}/pull/{number[1]}" in prs:
                standalone.pop((repo, sha), None)
                break
            if copied_from_project(repo, commit):
                standalone.pop((repo, sha), None)
                break
            found = False
            for item in api(f"repos/{repo}/commits/{sha}/pulls", per_page=100):
                base_repo = item["base"]["repo"]
                if base_repo["private"] or base_repo["full_name"].lower() != repo.lower():
                    continue
                pr = normalize(item, repo, config)
                if pr:
                    prs[pr["html_url"]] = {**prs.get(pr["html_url"], {}), **pr}
                    found = True
            if found:
                standalone.pop((repo, sha), None)
                covered.pop(repo, None)
                break
            if sha in pr_commit_shas(repo):
                standalone.pop((repo, sha), None)
                break
            if repo not in repo_info:
                repo_info[repo] = api(f"repos/{repo}")
            info = repo_info[repo]
            if info["private"] or info["fork"]:
                continue
            branch = info["default_branch"]
            try:
                # Status remains on every page; page 2 omits large file diffs.
                comparison = api(f"repos/{repo}/compare/{sha}...{quote(branch, safe='')}", per_page=1, page=2)
            except HTTPError as error:
                if error.code == 404:
                    continue
                raise
            if comparison["status"] not in ("ahead", "identical"):
                standalone.pop((repo, sha), None)
                continue
            standalone[(repo, sha)] = {"repo": repo, "sha": sha, "branch": branch,
                "html_url": f"https://github.com/{repo}/commit/{sha}",
                "title": commit["commit"]["message"].splitlines()[0],
                "committed_at": commit["commit"]["committer"]["date"]}
            break
    # Reconcile every project: copied histories can contain commits from a PR in
    # another repository, and a later discovered PR can cover earlier candidates.
    if standalone:
        all_pr_shas = set().union(*(pr_commit_shas(repo) for repo in {p["repo"] for p in prs.values()}))
        standalone = {key: c for key, c in standalone.items() if c["sha"] not in all_pr_shas}
    return (sorted(prs.values(), key=lambda p: (p["merged_at"], p["html_url"]), reverse=True),
            sorted(standalone.values(), key=lambda c: (c["committed_at"], c["html_url"]), reverse=True))


def recognition_badges(readme, source):
    urls = list(dict.fromkeys(html.unescape(value.rstrip(".,;")) for value in
                             re.findall(r'https://[^\s<>"\')]+', readme)))
    rules = [
        ("hg", "HelloGitHub", "RECOMMENDED BY", r"https://hellogithub\.com/repository/[\w-]+", "https://api.hellogithub.com/v1/widgets/recommend.svg?"),
        ("ts", "GitHub Trending", "TRENDING RECORD", r"https://trendshift\.io/repositories/\d+", "https://trendshift.io/api/badge/repositories/"),
        ("ph", "Product Hunt", "FIND US ON", r"https://(?:www\.)?producthunt\.com/(?:posts|products)/[\w-]+", "https://api.producthunt.com/widgets/embed-image/"),
        ("award", "JavaScript Open Source Award 2026 — AI Project of the Year", "WINNER", r"https://tanstack\.com/blog/tanstack-open-source-awards-2026", "https://raw.githubusercontent.com/TanStack/ai/"),
    ]
    badges = []
    for kind, name, label, link_pattern, image_prefix in rules:
        link = next((url for url in urls if re.fullmatch(link_pattern + r"(?:\?[^#]*)?(?:#[^\s]*)?", url)), None)
        image = next((url for url in urls if url.startswith(image_prefix) and
                      (kind != "award" or "js-open-source-award-2026-ai-project-of-the-year.svg" in url)), None)
        if link and image:
            badges.append({"kind": kind, "name": name, "label": label, "url": link, "image": image, "source": source})
    return badges


def project_info(repo, config, old):
    try:
        info = api(f"repos/{repo}")
    except HTTPError as error:
        if error.code != 404 or not old:
            raise
        print(f"::warning::GitHub returned 404 for {repo}. Keeping its last published project details.", flush=True)
        return old
    if info["private"]:
        raise RuntimeError(f"Refusing to publish private repository {repo}")
    try:
        readme = api(f"repos/{repo}/readme")
        content = base64.b64decode(readme["content"]).decode("utf-8", errors="replace")
        badges = recognition_badges(content, readme["html_url"])
    except HTTPError as error:
        if error.code != 404:
            raise
        badges = old.get("badges", [])
    return {"repo": repo, "name": config["project_names"].get(repo, info["name"]),
            "stars": info["stargazers_count"], "description": info.get("description") or "",
            "url": info["html_url"], "badges": badges}


def stars(value):
    return f"{value / 1000:.1f}k" if value >= 1000 else str(value)


def content_signature(data):
    visible = {"prs": [{k:v for k,v in p.items() if k not in ("commit_shas", "merge_commit_fingerprint")} for p in data["prs"]],
               "commits": data.get("commits", []),
               "projects": [dict(p, stars=stars(p["stars"])) for p in data["projects"]]}
    digest = hashlib.sha256(json.dumps(visible, sort_keys=True, ensure_ascii=False).encode())
    for path in (Path(__file__), TEMPLATE, CONFIG_FILE, ROOT / "assets/fonts/JetBrainsMono-Regular.ttf", ROOT / "assets/fonts/JetBrainsMono-Bold.ttf"):
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") if path.suffix != ".ttf" else path.read_bytes())
    return digest.hexdigest()


def panel_signature():
    try:
        with Image.open(OUT) as image:
            return image.info.get("comment", b"").decode()
    except (OSError, UnicodeDecodeError):
        return ""


def build_site(data):
    SITE.mkdir(exist_ok=True)
    (SITE / "fonts").mkdir(exist_ok=True)
    for name in ("JetBrainsMono-Regular.ttf", "JetBrainsMono-Bold.ttf"):
        (SITE / "fonts" / name).write_bytes((ROOT / "assets/fonts" / name).read_bytes())
    (SITE / ".nojekyll").touch()
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    page = TEMPLATE.read_text(encoding="utf-8").replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    (SITE / "index.html").write_text(page, encoding="utf-8")


def collect():
    try:
        collect_snapshot()
    except (HTTPError, subprocess.TimeoutExpired) as error:
        # An upstream outage must not replace a valid panel with partial data.
        # Permanent errors (e.g. missing permissions) still fail visibly.
        transient = isinstance(error, subprocess.TimeoutExpired) or (
            rate_limited(error) or error.code in (500, 502, 503, 504))
        if not transient or not all(path.is_file() for path in (DATA_FILE, OUT, SITE / "index.html")):
            raise
        reason = "request timed out" if isinstance(error, subprocess.TimeoutExpired) else f"HTTP {error.code}"
        print(f"::warning::Contribution refresh deferred: GitHub API {reason} after retries. "
              "The previous published panel is unchanged; the next run will retry.", flush=True)
        if output := os.environ.get("GITHUB_OUTPUT"):
            with open(output, "a", encoding="utf-8") as stream:
                stream.write("changed=false\ndeferred=true\n")
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as stream:
                stream.write(f"### Contribution refresh deferred\n\nGitHub API: {reason}. "
                             "The last published data, GIF and sync time were preserved. "
                             "No new data was published; the next run will retry.\n")


def collect_snapshot():
    old = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {"prs": [], "projects": []}
    config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    commit_since = None
    if old.get("updated_at") and os.environ.get("FULL_HISTORY", "").lower() != "true":
        now = datetime.now(TZ)
        previous_update = datetime.fromisoformat(old.get("updated_at", now.isoformat()))
        # Overlap recent runs for indexing delay; cover a longer outage too.
        # Daily full scans also discover old commits in PRs merged much later.
        commit_since = min(now - timedelta(days=7), previous_update - timedelta(days=1))
        commit_since = commit_since.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    prs, commits = merged_prs(old["prs"], config, old.get("commits", []), commit_since)
    activity = sorted(prs + commits, key=lambda p: p.get("merged_at") or p["committed_at"], reverse=True)
    repos = list(dict.fromkeys(p["repo"] for p in activity))
    existing = {p["repo"]: p for p in old["projects"]}
    print(f"Checking recognition badges in {len(repos)} project READMEs...", flush=True)
    with ThreadPoolExecutor(max_workers=6) as pool:
        projects = list(pool.map(lambda repo: project_info(repo, config, existing.get(repo, {})), repos))
    data = {"prs": prs, "commits": commits, "projects": projects}
    signature = content_signature(data)
    changed = signature != panel_signature() or not (SITE / "index.html").exists()
    if changed:
        data.update(updated_at=datetime.now(TZ).isoformat(timespec="seconds"), signature=signature)
        build_site(data)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            stream.write(f"changed={str(changed).lower()}\n")
    print(f"{'Changed' if changed else 'No visible changes'}: {len(prs)} merged PRs + {len(commits)} main-branch commits across {len(projects)} projects")


def render_panel():
    from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout
    from functools import partial

    data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(SITE)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            options = {"headless": True}
            if executable := os.environ.get("CHROMIUM_EXECUTABLE_PATH"):
                options["executable_path"] = executable
            browser = playwright.chromium.launch(**options)
            page = browser.new_page(viewport={"width": 1288, "height": 1100}, device_scale_factor=1)
            page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
            page.evaluate("document.fonts.ready")
            try:
                page.wait_for_function("[...document.images].every(image => image.complete)", timeout=15000)
            except BrowserTimeout:
                pass
            page.evaluate("[...document.images].filter(i => !i.naturalWidth).forEach(i => { i.hidden=true; i.parentElement.classList.add('unavailable') })")
            page.add_style_tag(content=".cursor{animation:none!important;opacity:1!important}a{text-decoration:none!important}")
            panel = page.locator(".monitor")
            image = Image.open(BytesIO(panel.screenshot())).convert("RGB")
            frame = image.quantize(colors=128, method=Image.Quantize.MEDIANCUT)
            page.add_style_tag(content=".cursor{opacity:0!important}")
            other = Image.open(BytesIO(panel.screenshot())).convert("RGB").quantize(palette=frame)
            OUT.parent.mkdir(exist_ok=True)
            frame.save(OUT, format="GIF", save_all=True, append_images=[other], duration=[2400, 700],
                       loop=0, optimize=True, disposal=1, comment=data["signature"].encode())
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print(f"Rendered the first 6 projects to {OUT}; all projects available on Pages")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--render", action="store_true")
    args = parser.parse_args()
    render_panel() if args.render else collect()
