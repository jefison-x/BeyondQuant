import copy
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("contribution", ROOT / "scripts/ci/check-contribution.py")
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)
HEAD = "a" * 40
DIGEST = "b" * 64


class ContributionTests(unittest.TestCase):
    def setUp(self):
        self.pr = {"number": 1, "state": "open", "base": {"ref": "main", "repo": {"full_name": policy.REPOSITORY}},
                   "head": {"sha": HEAD}, "user": {"login": "contributor", "type": "User"}}
        self.commits = [{"author": self.pr["user"], "commit": {"message": "original change"}}]
        self.comments = [{"user": self.pr["user"], "body": policy.acceptance(1, HEAD, DIGEST)}]
        self.reviews = [{"user": {"login": policy.MAINTAINER}, "state": "APPROVED",
                         "commit_id": HEAD, "submitted_at": "2026-09-05T00:00:00Z"}]

    def evaluate(self):
        return policy.evaluate(self.pr, self.commits, self.comments, self.reviews, DIGEST, HEAD)

    def test_exact_head_and_base_agreement_with_review_pass(self):
        self.assertEqual(self.evaluate(), [])

    def test_checkbox_body_and_other_account_are_not_acceptance(self):
        for body in ("[x] CLA accepted", policy.acceptance(1, "c" * 40, DIGEST),
                     policy.acceptance(1, HEAD, "c" * 64), policy.acceptance(2, HEAD, DIGEST)):
            self.comments[0]["body"] = body
            self.assertTrue(self.evaluate())
        self.comments[0] = {"user": {"login": "someone-else", "type": "User"}, "body": policy.acceptance(1, HEAD, DIGEST)}
        self.assertTrue(self.evaluate())

    def test_owner_pr_needs_no_self_signature_but_not_forged_git_author(self):
        self.pr["user"] = {"login": policy.MAINTAINER, "type": "User"}
        self.commits[0]["author"] = self.pr["user"]
        self.comments = []
        self.reviews = []
        self.assertEqual(self.evaluate(), [])
        self.pr["user"] = {"login": "outsider", "type": "User"}
        self.assertTrue(self.evaluate())

    def test_missing_unmapped_bot_and_coauthored_commits_fail_closed(self):
        for author in (None, {"login": "robot", "type": "Bot"}):
            self.commits[0]["author"] = author
            self.assertTrue(self.evaluate())
        self.commits[0]["author"] = self.pr["user"]
        self.commits[0]["commit"]["message"] += "\nCo-authored-by: Unverified <test@example.invalid>"
        self.assertTrue(self.evaluate())
        self.commits = []
        self.assertTrue(self.evaluate())

    def test_review_required_on_current_head_and_latest_decision(self):
        self.reviews[0]["commit_id"] = "c" * 40
        self.assertTrue(self.evaluate())
        self.reviews[0]["commit_id"] = HEAD
        rejected = copy.deepcopy(self.reviews[0])
        rejected.update(state="CHANGES_REQUESTED", submitted_at="2026-09-05T01:00:00Z")
        self.reviews.append(rejected)
        self.assertTrue(self.evaluate())

    def test_closed_wrong_repository_or_stale_revision_fails(self):
        self.pr["state"] = "closed"
        self.assertTrue(self.evaluate())
        self.pr["state"] = "open"
        self.pr["head"]["sha"] = "c" * 40
        self.assertTrue(self.evaluate())
        self.pr["head"]["sha"] = HEAD
        self.pr["base"]["repo"]["full_name"] = "someone/fork"
        self.assertTrue(self.evaluate())

    def test_third_party_commits_need_their_own_acceptance(self):
        self.commits.append({"author": {"login": "coauthor", "type": "User"}, "commit": {"message": "second change"}})
        self.assertTrue(self.evaluate())
        self.comments.append({"user": {"login": "coauthor", "type": "User"}, "body": policy.acceptance(1, HEAD, DIGEST)})
        self.assertEqual(self.evaluate(), [])

    def test_bot_cannot_accept_on_behalf_of_individual(self):
        self.comments[0]["user"] = {"login": "contributor", "type": "Bot"}
        self.assertTrue(self.evaluate())


class DependabotTests(unittest.TestCase):
    def setUp(self):
        bot = {"type": "Bot", "login": "dependabot[bot]", "id": 49699333}
        repo = {"full_name": policy.REPOSITORY}
        self.pr = {"state": "open", "user": bot, "base": {"repo": repo, "ref": "main"},
                   "head": {"sha": HEAD, "repo": repo, "ref": "dependabot/npm_and_yarn/services/mcp/security"},
                   "changed_files": 1, "commits": 1}
        self.commit = {"author": bot.copy(), "sha": HEAD, "commit": {"verification": {"verified": True}}}
        self.files = [{"filename": "services/mcp/package-lock.json", "status": "modified"}]
        self.review = {"user": {"login": policy.MAINTAINER, "type": "User"}, "state": "APPROVED",
                       "commit_id": HEAD, "body": "BYQ dependency provenance reviewed"}

    def evaluate(self):
        return policy.evaluate(self.pr, [self.commit], [], [self.review], DIGEST, HEAD, self.files)

    def test_only_verified_upstream_metadata_after_owner_provenance_review(self):
        self.assertEqual(self.evaluate(), [])
        for obj, key, value in (
            (self.pr["user"], "id", 1), (self.pr["head"], "repo", {"full_name": "other/fork"}),
            (self.pr["head"], "ref", "unrelated"), (self.pr, "changed_files", 2), (self.pr, "commits", 2),
            (self.commit["author"], "login", "another[bot]"), (self.commit, "sha", "b" * 40),
            (self.commit["commit"]["verification"], "verified", False),
            (self.files[0], "status", "renamed"), (self.files[0], "filename", ".github/workflows/run.yml"),
            (self.review, "commit_id", "b" * 40), (self.review, "state", "DISMISSED"),
            (self.review, "body", "LGTM"), (self.review["user"], "login", "other"),
        ):
            with self.subTest(key=key, value=value):
                original = obj[key]
                obj[key] = value
                self.assertTrue(self.evaluate())
                obj[key] = original

    def test_no_grant_for_empty_or_coauthored_changes(self):
        self.commit["commit"]["message"] = "Co-authored-by: Unverified"
        self.assertTrue(self.evaluate())
        self.commit["commit"]["message"] = ""
        self.files.clear()
        self.pr["changed_files"] = 0
        self.assertTrue(self.evaluate())

    def test_owner_can_refresh_inventory_but_unrelated_commits_still_block(self):
        self.files.append({"filename": policy.NPM_INVENTORY, "status": "modified"})
        self.pr.update(changed_files=2, commits=2)
        owner = copy.deepcopy(self.commit)
        self.commit["sha"] = "c" * 40
        owner["author"] = {"type": "User", "login": policy.MAINTAINER}

        def check():
            return policy.evaluate(self.pr, [self.commit, owner], [], [self.review], DIGEST, HEAD, self.files)

        self.assertEqual(check(), [])
        owner["author"]["login"] = "someone"
        self.assertTrue(check())

    def test_pip_group_is_limited_to_python_declarations_and_its_inventory(self):
        paths = [p.relative_to(ROOT).as_posix() for p in sorted(ROOT.glob("services/*/pyproject.toml"))]
        self.pr["head"]["ref"] = "dependabot/pip/services/backend/python-security"
        self.files = [{"filename": p, "status": "modified"} for p in paths]
        self.pr["changed_files"] = len(paths)
        self.assertEqual(self.evaluate(), [])
        self.files.append({"filename": "docs/legal/python-dependency-inventory.json", "status": "modified"})
        self.pr["changed_files"] += 1
        self.assertEqual(self.evaluate(), [])
        for path in ("services/backend/app/main.py", "services/other/pyproject.toml",
                     "services/mcp/package.json", "docs/legal/npm-license-inventory.json"):
            with self.subTest(path=path):
                self.files[-1]["filename"] = path
                self.assertTrue(self.evaluate())
        self.files = self.files[:1]
        self.pr["changed_files"] = 1
        self.pr["head"]["ref"] = "dependabot/npm_and_yarn/security"
        self.assertTrue(self.evaluate())
        self.pr["head"]["ref"] = "dependabot/pip/services/backend/setuptools-84.1.0"
        self.assertEqual(self.evaluate(), [])
        self.review["body"] = ""
        self.assertTrue(self.evaluate())
