import copy
import runpy
import unittest
from pathlib import Path

gate = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/ci/check-github-gates.py"))
REPO = "jefison-x/BeyondQuant"
HEAD, BASE = "a" * 40, "b" * 40


def evidence():
    repo = {"full_name": REPO, "allow_auto_merge": True, "allow_squash_merge": True}
    base = {"sha": BASE, "ref": "main", "repo": repo}
    head = {"sha": HEAD, "repo": repo}
    author = {"type": "User", "login": "jefison-x"}
    pr = {"base": base, "head": head, "state": "open", "draft": False, "number": 470, "user": author,
          "mergeable": True, "mergeable_state": "clean", "commits": 1, "comments": 0}
    run = {"id": 12, "run_attempt": 1, "name": "BeyondQuant CI", "head_sha": HEAD,
           "repository": repo, "event": "pull_request", "path": ".github/workflows/ci-selfhosted.yml",
           "status": "completed", "conclusion": "success", "check_suite_id": 42,
           "pull_requests": [{"number": 470, "base": base, "head": head}]}
    names = ["local-ci", "ci-gate", "contribution"]
    rules = {"contexts": names[:2], "enforcement_level": "everyone",
             "checks": [{"context": name, "app_id": 15368} for name in names[:2]]}
    branch = {"name": "main", "protected": True, "commit": {"sha": BASE},
              "protection": {"enabled": True, "required_status_checks": rules}}
    jobs = [{"id": i, "name": name, "run_id": 12, "run_attempt": 1, "head_sha": HEAD,
             "status": "completed", "conclusion": "success"} for i, name in enumerate(names, 1)]
    checks = [{**j, "app": {"id": 15368}, "check_suite": {"id": 42}} for j in jobs]
    return {"repo": repo, "branch": branch, "pr": pr, "final_pr": copy.deepcopy(pr),
            "protection_error": {"status": "403", "message": "Resource not accessible by integration"},
            "rulesets": [], "runs": {"total_count": 1, "workflow_runs": [run]},
            "jobs": {"total_count": 3, "jobs": jobs}, "checks": {"total_count": 3, "check_runs": checks},
            "reviews": [], "commits": [{"author": author, "commit": {}, "sha": HEAD}], "comments": []}


class ConnectorGate(unittest.TestCase):
    def check(self, data, draft=False):
        gate["connector_preflight"](data, REPO, 470, HEAD, BASE, draft, "digest")

    def test_ready_and_draft_are_distinct(self):
        self.check(evidence())
        data = evidence()
        for key in ("pr", "final_pr"):
            data[key]["draft"] = True
        with self.assertRaises(ValueError):
            self.check(data)
        self.check(data, True)

    def test_no_partial_or_stale_pass(self):
        for path, value in [
            ("protection_error.status", "401"), ("protection_error.message", "rate limited"),
            ("branch.protected", False), ("branch.commit.sha", HEAD), ("rulesets", [{}]),
            ("branch.protection.required_pull_request_reviews", {"required_approving_review_count": 1}),
            ("branch.protection.required_status_checks.strict", False),
            ("branch.protection.enforce_admins", {"enabled": False}),
            ("branch.protection.required_status_checks.enforcement_level", "non_admins"),
            ("branch.protection.required_status_checks.contexts", ["local-ci", "ci-gate", "other"]),
            ("repo.allow_auto_merge", False), ("final_pr.head.sha", BASE), ("pr.mergeable_state", "blocked"),
            ("jobs.jobs.0.run_attempt", 2), ("jobs.jobs.1.conclusion", "skipped"),
            ("checks.check_runs.0.app.id", 5), ("checks.total_count", 4),
            ("runs.workflow_runs.0.head_sha", BASE), ("runs.workflow_runs.0.event", "push"),
            ("runs.workflow_runs.0.pull_requests.0.number", 471),
            ("reviews", [{"user": {"login": "reviewer"}, "state": "CHANGES_REQUESTED"}]),
            ("commits.0.author.type", "Bot"),
        ]:
            with self.subTest(path=path):
                data = evidence()
                obj = data
                *parts, last = path.split(".")
                for part in parts:
                    obj = obj[int(part) if part.isdigit() else part]
                obj[last] = value
                with self.assertRaises(ValueError):
                    self.check(data)

    def test_dependabot_requires_complete_files_and_stable_identity(self):
        data = evidence()
        bot = {"login": "dependabot[bot]", "type": "Bot", "id": 49699333}
        for key in ("pr", "final_pr"):
            data[key].update(user=bot, changed_files=1)
            data[key]["head"]["ref"] = "dependabot/npm_and_yarn/services/mcp/update"
        data["commits"][0].update(author=bot, commit={"verification": {"verified": True}})
        data["reviews"] = [{"user": {"login": "jefison-x", "type": "User"}, "state": "APPROVED",
                            "commit_id": HEAD, "body": "BYQ dependency provenance reviewed"}]
        with self.assertRaises(ValueError):
            self.check(data)
        data["files"] = [{"filename": "services/mcp/package-lock.json", "status": "modified"}]
        self.check(data)
        for change in ({"changed_files": 2}, {"user": {"type": "User", "login": "jefison-x"}}):
            stale = copy.deepcopy(data)
            stale["final_pr"].update(change)
            with self.assertRaises(ValueError):
                self.check(stale)
