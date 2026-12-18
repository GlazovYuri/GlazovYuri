"""Generate public GitHub profile statistics from all currently reachable branches."""
from __future__ import annotations

import datetime as dt
import html
import json
import subprocess
from collections import Counter, defaultdict, deque
from pathlib import Path
import time

ROOT = Path(__file__).resolve().parents[1]
LOGIN = "GlazovYuri"
SEEDS = ROOT / "scripts" / "public-repositories.json"
FEATURED = (
    "SPbUnited-Humanoid/PAcmaHS",
    "SPbUnited/PAcmaCS",
    "arsenier/nedoROS",
    "GlazovYuri/IMBA_TV",
    "SPbUnited/team-website",
)


def gql(query, *, allow_missing_repos=False):
    result = subprocess.run(
        ["gh", "api", "graphql", "-f", f"query={query}"],
        capture_output=True, text=True,
    )
    try:
        body = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError("GitHub GraphQL request failed") from None
    errors = body.get("errors", [])
    if errors and not (
        allow_missing_repos and all(e.get("type") == "NOT_FOUND" for e in errors)
    ):
        raise RuntimeError("GraphQL: " + "; ".join(e["message"] for e in errors))
    if not body.get("data"):
        raise RuntimeError("GitHub returned no GraphQL data")
    return body["data"]


def chunks(values, size):
    for index in range(0, len(values), size):
        yield values[index:index + size]


def owner_is_me(repo):
    return repo.split("/", 1)[0].lower() == LOGIN.lower()


def public_profile():
    name = json.dumps(LOGIN)
    after = ""
    own = set()
    while True:
        user = gql(f"""
            query {{ user(login:{name}) {{
              id createdAt
              repositories(first:100,privacy:PUBLIC,ownerAffiliations:[OWNER]{after}) {{
                nodes {{ nameWithOwner isPrivate }}
                pageInfo {{ hasNextPage endCursor }}
              }}
            }} }}
        """)["user"]
        repos = user["repositories"]
        own.update(repo["nameWithOwner"] for repo in repos["nodes"] if not repo["isPrivate"])
        if not repos["pageInfo"]["hasNextPage"]:
            return user["id"], dt.date.fromisoformat(user["createdAt"][:10]), own
        after = ",after:" + json.dumps(repos["pageInfo"]["endCursor"])


def profile_repositories(created, today):
    """Discover contributions across years and count public profile PRs."""
    found = set()
    pull_requests = 0
    fields = {
        "commitContributionsByRepository", "pullRequestContributionsByRepository",
        "issueContributionsByRepository", "pullRequestReviewContributionsByRepository",
    }

    def interval(start, end):
        selection = "\n".join(
            f"{field}(maxRepositories:100) {{ repository {{ nameWithOwner isPrivate }} contributions {{ totalCount }} }}"
            for field in sorted(fields)
        )
        user = gql(f"""
            query {{ user(login:{json.dumps(LOGIN)}) {{
              contributionsCollection(from:"{start}T00:00:00Z",to:"{end}T23:59:59Z") {{ {selection} }}
            }} }}
        """)["user"]
        collection = user["contributionsCollection"]
        # The API caps the number of repositories per interval. Split at the cap.
        if any(len(collection[key]) >= 100 for key in fields):
            if start == end:
                raise RuntimeError("Contribution repository limit exceeded in one day")
            midpoint = start + (end - start) // 2
            left_repos, left_prs = interval(start, midpoint)
            right_repos, right_prs = interval(midpoint + dt.timedelta(days=1), end)
            return left_repos | right_repos, left_prs + right_prs
        public = {
            entry["repository"]["nameWithOwner"]
            for field in fields for entry in collection[field]
            if not entry["repository"]["isPrivate"]
        }
        prs = sum(
            entry["contributions"]["totalCount"]
            for entry in collection["pullRequestContributionsByRepository"]
            if not entry["repository"]["isPrivate"]
        )
        return public, prs

    for year in range(created.year, today.year + 1):
        start = max(dt.date(year, 1, 1), created)
        end = min(dt.date(year, 12, 31), today)
        repos, count = interval(start, end)
        found.update(repos)
        pull_requests += count
        time.sleep(0.35)
    return found, pull_requests


def public_events():
    result = subprocess.run(
        ["gh", "api", f"users/{LOGIN}/events/public?per_page=100", "--paginate", "--slurp"],
        capture_output=True, check=True, text=True,
    )
    events = [event for page in json.loads(result.stdout) for event in page if event["public"]]
    return [
        {"type": event["type"], "repo": event["repo"]["name"], "created_at": event["created_at"]}
        for event in events
    ]


def repo_lookup(name):
    owner, repo = name.split("/", 1)
    return f"repository(owner:{json.dumps(owner)},name:{json.dumps(repo)})"


def get_public_branch_tips(names):
    """List refs/heads, preserving visibility boundaries and paging all refs."""
    pending = deque((name, None) for name in sorted(set(names), key=str.lower))
    public = {}
    while pending:
        batch = [pending.popleft() for _ in range(min(len(pending), 20))]
        fields = []
        for index, (name, cursor) in enumerate(batch):
            after = ",after:" + json.dumps(cursor) if cursor else ""
            fields.append(f"""
                r{index}:{repo_lookup(name)} {{
                  nameWithOwner isPrivate
                  refs(refPrefix:"refs/heads/",first:100{after}) {{
                    totalCount nodes {{ target {{ oid }} }}
                    pageInfo {{ hasNextPage endCursor }}
                  }}
                }}
            """)
        data = gql("query {" + "\n".join(fields) + "}", allow_missing_repos=True)
        for index, (name, cursor) in enumerate(batch):
            repo = data.get(f"r{index}")
            if not repo or repo["isPrivate"]:
                public.pop(name, None)
                continue
            refs = repo["refs"]
            item = public.setdefault(repo["nameWithOwner"], [])
            item.extend(node["target"]["oid"] for node in refs["nodes"])
            if refs["pageInfo"]["hasNextPage"]:
                pending.append((repo["nameWithOwner"], refs["pageInfo"]["endCursor"]))
            elif len(item) != refs["totalCount"]:
                raise RuntimeError("Branch count changed during update")
        time.sleep(0.45)
    return public


def authored_histories(user_id, public_branches):
    """Collect histories by immutable tip. Deduplicate identical tips and paginate."""
    tips = {}
    for repo, refs in public_branches.items():
        for oid in refs:
            tips.setdefault(oid, repo)
    pending = deque((oid, repo, None) for oid, repo in tips.items())
    histories = defaultdict(dict)
    while pending:
        batch = [pending.popleft() for _ in range(min(len(pending), 22))]
        groups = defaultdict(list)
        for index, (oid, repo, cursor) in enumerate(batch):
            after = ",after:" + json.dumps(cursor) if cursor else ""
            groups[repo].append(f"""
                t{index}:object(oid:{json.dumps(oid)}) {{ ... on Commit {{
                  history(first:100,author:{{id:{json.dumps(user_id)}}}{after}) {{
                    totalCount nodes {{ oid authoredDate }}
                    pageInfo {{ hasNextPage endCursor }}
                  }}
                }} }}
            """)
        aliases = {repo: f"r{index}" for index, repo in enumerate(groups)}
        query = "query {" + "\n".join(
            f"{aliases[repo]}:{repo_lookup(repo)} {{isPrivate {' '.join(fields)} }}"
            for repo, fields in groups.items()
        ) + "}"
        data = gql(query)
        for index, (oid, repo, cursor) in enumerate(batch):
            item = data.get(aliases[repo])
            if not item or item["isPrivate"] or not item.get(f"t{index}"):
                raise RuntimeError("A repository or branch changed visibility/history during update")
            history = item[f"t{index}"]["history"]
            histories[oid].update((node["oid"], node["authoredDate"]) for node in history["nodes"])
            if history["pageInfo"]["hasNextPage"]:
                pending.append((oid, repo, history["pageInfo"]["endCursor"]))
            elif len(histories[oid]) != history["totalCount"]:
                raise RuntimeError("Commit history changed during pagination")
        time.sleep(0.45)
    return {
        repo: {sha: date for tip in refs for sha, date in histories[tip].items()}
        for repo, refs in public_branches.items()
    }


def summary_from_histories(repos, own_public_count, prs, events, today):
    commits = {sha: date for history in repos.values() for sha, date in history.items()}
    active_repos = [name for name, history in repos.items() if history]
    start = today - dt.timedelta(days=364)
    daily = Counter()
    for authored_at in commits.values():
        day = dt.datetime.fromisoformat(authored_at.replace("Z", "+00:00")).astimezone(dt.timezone.utc).date()
        if start <= day <= today:
            daily[day] += 1
    pushes = [e for e in events if e["type"] == "PushEvent"]
    return {
        "today": today,
        "commits": len(commits),
        "prs": prs,
        "own_repos": own_public_count,
        "repos_with_commits": len(active_repos),
        "external_repos": sum(not owner_is_me(repo) for repo in active_repos),
        "daily": daily,
        "recent_pushes": len(pushes),
        "external_pushes": sum(not owner_is_me(e["repo"]) for e in pushes),
        "feed_since": min((e["created_at"][:10] for e in events), default=None),
        "repo_counts": {name: len(repos.get(name, {})) for name in FEATURED},
    }


def render_svg(summary):
    today = summary["today"]
    daily = summary["daily"]
    recent = sum(daily.values())
    start = today - dt.timedelta(days=364)
    monday = start - dt.timedelta(days=start.weekday())
    shades = ("#1e2b30", "#214d40", "#307e59", "#4fc68c", "#82f6c0")
    label = html.escape
    desc = (
        f"{summary['commits']} unique public commits across all discovered branches; "
        f"{recent} in the last 365 days; {summary['prs']} public pull request contributions."
    )
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="1140" height="396" viewBox="0 0 1140 396" role="img">',
           f'<title>GlazovYuri · Public GitHub activity</title><desc>{label(desc)}</desc>',
           '<rect width="1140" height="396" rx="22" fill="#0b1216"/>',
           '<g font-family="Menlo,Consolas,Liberation Mono,monospace">']

    def txt(x, y, value, size, fill="#c6d6d9", weight=500, anchor="start"):
        out.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{fill}" font-weight="{weight}" text-anchor="{anchor}">{label(str(value))}</text>')

    out.append('<circle cx="48" cy="42" r="5" fill="#82f6c0"/>')
    txt(65, 48, "PUBLIC GITHUB ACTIVITY", 19, "#82f6c0", 700)
    txt(1094, 48, f"UPDATED {today.isoformat()} UTC", 15, "#859b9e", anchor="end")

    metrics = [
        (summary["commits"], "Unique commits", "All public branches"),
        (summary["prs"], "Pull requests", "GitHub profile contributions"),
        (summary["repos_with_commits"], "Repo histories", f'{summary["external_repos"]} under other owners'),
        (summary["own_repos"], "Public repositories", "Owned by GlazovYuri"),
    ]
    for index, (number, title, detail) in enumerate(metrics):
        x = 48 + index * 272
        if index:
            out.append(f'<path d="M{x-20} 75v93" stroke="#29363a"/>')
        txt(x, 120, f"{number:,}", 43, "#ffbd73" if index == 0 else "#eaf3ed", 700)
        txt(x, 146, title, 17, "#82f6c0", 600)
        txt(x, 166, detail, 13, "#859b9e")
    out.append('<path d="M48 183H1092" stroke="#29363a"/>')
    txt(48, 216, "LAST 365 DAYS", 16, "#82f6c0", 600)
    txt(48, 272, f"{recent:,}", 44, "#eaf3ed", 700)
    txt(48, 294, "authored commits", 16)
    txt(48, 316, f"{len(daily)} active days", 15, "#859b9e")

    x0, y0, cell = 260, 222, 15.4
    date = monday
    months = set()
    while date <= today:
        col = (date - monday).days // 7
        row = date.weekday()
        x = x0 + col * cell
        y = y0 + row * cell
        if date >= start:
            count = daily[date]
            strength = 0 if count == 0 else 1 if count <= 2 else 2 if count <= 5 else 3 if count <= 10 else 4
            out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="12.2" height="12.2" rx="2.2" fill="{shades[strength]}"><title>{date.isoformat()}: {count} commits</title></rect>')
            key = (date.year, date.month)
            if key not in months:
                months.add(key)
                if date.day <= 7 or date == start:
                    txt(round(x), 210, date.strftime("%b"), 12, "#9aafb1")
        date += dt.timedelta(days=1)

    txt(260, 340, "Less", 13, "#859b9e")
    for index, shade in enumerate(shades):
        out.append(f'<rect x="{307 + index * 16}" y="329" width="12" height="12" rx="2" fill="{shade}"/>')
    txt(392, 340, "More", 13, "#859b9e")
    push_label = f'{summary["recent_pushes"]} recent public pushes · {summary["external_pushes"]} to other owners'
    if summary["feed_since"]:
        push_label += f' · feed since {summary["feed_since"]}'
    txt(48, 375, push_label, 14, "#9aafb1")
    out.append("</g></svg>")
    return "\n".join(out) + "\n"


def sync_featured_counts(readme, counts):
    text = readme.read_text(encoding="utf-8")
    import re
    for repo, count in counts.items():
        start = f"<!-- commits:{repo} -->"
        end = f"<!-- /commits:{repo} -->"
        expression = re.escape(start) + r".*?" + re.escape(end)
        new = start + f"<strong>{count:,} commits</strong>" + end
        text, changes = re.subn(expression, lambda _: new, text, count=1)
        if changes != 1:
            raise RuntimeError(f"Featured repository marker missing: {repo}")
    return text


def main():
    today = dt.datetime.now(dt.timezone.utc).date()
    user_id, created, own = public_profile()
    discovered, prs = profile_repositories(created, today)
    events = public_events()
    event_repos = {e["repo"] for e in events if e["type"] in ("PushEvent", "PullRequestEvent")}
    seeds = set(json.loads(SEEDS.read_text()))
    candidates = {name.lower(): name for name in sorted(seeds | discovered | own | event_repos, key=str.lower)}
    branches = get_public_branch_tips(candidates.values())
    histories = authored_histories(user_id, branches)
    summary = summary_from_histories(histories, len(own), prs, events, today)
    # Never keep a repository whose visibility became private or inaccessible.
    public_repos = sorted(histories, key=str.lower)
    readme = ROOT / "README.md"
    updated_readme = sync_featured_counts(readme, summary["repo_counts"])
    assets = ROOT / "assets"
    (assets / "stats.svg").write_text(render_svg(summary), encoding="utf-8")
    (assets / "stats.json").write_text(json.dumps({
        "updated": today.isoformat(),
        "unique_public_commits": summary["commits"],
        "public_profile_prs": prs,
        "repos_with_commits": summary["repos_with_commits"],
        "own_public_repos": len(own),
        "recent_public_pushes": summary["recent_pushes"],
        "last_365_days_commits": sum(summary["daily"].values()),
        "featured": summary["repo_counts"],
    }, indent=2) + "\n", encoding="utf-8")
    readme.write_text(updated_readme, encoding="utf-8")
    SEEDS.write_text(json.dumps(public_repos, indent=2) + "\n", encoding="utf-8")
    print(f'Updated {summary["commits"]} unique public commits in {summary["repos_with_commits"]} repos.')


if __name__ == "__main__":
    main()
