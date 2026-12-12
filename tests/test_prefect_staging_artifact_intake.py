import base64
import hashlib
import unittest

from deploy.prefect_staging_artifact_intake import (
    BRANCH, CI_WORKFLOW_ID, REPO, SOURCE_PATH, verified_source,
)


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.head = "a" * 40
        self.merge = "b" * 40
        self.data = b"VALUE = 1\n"
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.pull = {
            "merged": True, "merge_commit_sha": self.merge,
            "head": {"repo": {"full_name": REPO}, "sha": self.head},
            "base": {"repo": {"full_name": REPO}, "ref": BRANCH},
        }
        self.comparison = {"status": "ahead", "merge_base_commit": {"sha": self.merge}}
        self.run = {"workflow_id": CI_WORKFLOW_ID, "head_sha": self.head,
                    "event": "push", "run_number": 23, "id": 42,
                    "status": "completed", "conclusion": "success"}
        self.blob = {"type": "file", "path": SOURCE_PATH, "size": len(self.data),
                     "encoding": "base64", "content": base64.b64encode(self.data).decode()}
        self.merge_blob = self.blob.copy()
        self.requests = []

    def api(self, endpoint):
        self.requests.append(endpoint)
        if "/pulls/" in endpoint:
            return self.pull
        if "/compare/" in endpoint:
            return self.comparison
        if "/actions/" in endpoint:
            return {"workflow_runs": [self.run]}
        if endpoint.endswith(self.merge):
            return self.merge_blob
        return self.blob

    def test_exact_approved_blob(self):
        self.assertEqual(verified_source(self.api, 7, self.head, self.digest), (self.data, 42))
        self.assertEqual(len([s for s in self.requests if "/contents/" in s]), 2)

    def test_wrong_branch_requests_no_blob(self):
        self.pull["base"]["ref"] = "main"
        with self.assertRaisesRegex(ValueError, "outside"):
            verified_source(self.api, 7, self.head, self.digest)
        self.assertEqual(len(self.requests), 1)

    def test_reverted_merge_requests_no_blob(self):
        self.comparison["status"] = "diverged"
        with self.assertRaisesRegex(ValueError, "absent"):
            verified_source(self.api, 7, self.head, self.digest)

    def test_pending_ci_requests_no_blob(self):
        self.run.update(status="in_progress", conclusion=None)
        with self.assertRaisesRegex(ValueError, "no passing CI"):
            verified_source(self.api, 7, self.head, self.digest)
        self.assertFalse(any("/contents/" in item for item in self.requests))

    def test_wrong_digest_aborts(self):
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            verified_source(self.api, 7, self.head, "0" * 64)

    def test_merge_blob_differs(self):
        self.merge_blob["content"] = base64.b64encode(b"VALUE = 2\n").decode()
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            verified_source(self.api, 7, self.head, self.digest)
