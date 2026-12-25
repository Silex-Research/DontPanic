"""Read-only candidate discovery. Never copy uncurated prose to the draft."""

import json
import re
import subprocess

from .cases import REPO, SHA, text

FOLLOW = re.compile(r"(?:\bfollow[- ]?ups? from|\bfound in)\b[^\n]*?\breview of #(\d+)", re.I)
FIX = re.compile(r"\b(?:fix(?:es|ed|ing)?|corrects?|resolves?)\b", re.I)
REFERENCE = re.compile(r"#(\d+)\b")


def gh(args):
    argv = ["gh", *args]
    result = subprocess.run(argv, capture_output=True, check=True, timeout=120)  # noqa: S603
    return json.loads(result.stdout)


def collect(repos, reviewer, runner=gh):
    drafts = []
    for repo in repos:
        root = "repos/" + text(repo, REPO)

        def pages(endpoint, root=root):
            return [
                row
                for page in runner(["api", "--paginate", "--slurp", root + endpoint])
                for row in page
            ]

        pulls = {p["number"]: p for p in pages("/pulls?state=all&per_page=100")}

        def add(n, source, sha, origin, repo=repo):
            drafts.append(
                dict(
                    id=f"{repo.replace('/', '-')}-{n}-{origin}",
                    repo=repo,
                    pr=n,
                    kind="TODO",
                    source=source,
                    base_sha="RESOLVE",
                    prefix_sha=text(sha, SHA),
                    known_bugs=[],
                )
            )

        for n, pull in pulls.items():
            for review in pages(f"/pulls/{n}/reviews?per_page=100"):
                if (
                    review["state"] == "CHANGES_REQUESTED"
                    and (review.get("user") or {}).get("login", "").casefold()
                    == reviewer.casefold()
                    and review.get("commit_id")
                ):
                    add(
                        n,
                        "sentinel_changes_requested",
                        review["commit_id"],
                        f"review-{int(review['id'])}",
                    )
            description = pull["title"] + "\n" + (pull.get("body") or "")
            if pull.get("merged_at") and FIX.search(description):
                for ref in set(REFERENCE.findall(description)):
                    prior = pulls.get(int(ref))
                    if prior and prior.get("merged_at") and prior["merged_at"] < pull["merged_at"]:
                        add(int(ref), "post_merge_fix", prior["head"]["sha"], f"fix-{n}")
        for issue in pages("/issues?state=all&per_page=100"):
            if "pull_request" in issue:
                continue
            match = FOLLOW.search(issue.get("body") or "")
            if match and (n := int(match[1])) in pulls:
                add(n, "followup_issue", pulls[n]["head"]["sha"], f"issue-{int(issue['number'])}")
    return sorted(drafts, key=lambda d: d["id"])
