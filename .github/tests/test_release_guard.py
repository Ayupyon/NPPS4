import importlib.util
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "release_guard.py"
SPEC = importlib.util.spec_from_file_location("release_guard", SCRIPT)
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)

COMMIT = "a" * 40
ANNOTATED = "b" * 40
REPO = "example/project"
TOKEN = "test-token"


def valid_event():
    return {
        "ref": "refs/tags/v1.2.3",
        "created": True,
        "deleted": False,
        "forced": False,
        "before": "0" * 40,
        "after": COMMIT,
        "head_commit": {"id": COMMIT},
    }


def valid_env():
    return {
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/tags/v1.2.3",
        "GITHUB_REF_NAME": "v1.2.3",
        "GITHUB_SHA": COMMIT,
    }


class EventTests(unittest.TestCase):
    def test_accepts_new_canonical_lightweight_and_annotated_tags(self):
        event = valid_event()
        env = valid_env()
        self.assertEqual(guard.event_details(event, env), ("v1.2.3", COMMIT, COMMIT))
        event["after"] = ANNOTATED
        for sha in (ANNOTATED, COMMIT):
            env["GITHUB_SHA"] = sha
            self.assertEqual(guard.event_details(event, env), ("v1.2.3", ANNOTATED, COMMIT))

    def test_rejects_non_new_and_other_events(self):
        for key, value in (("created", False), ("deleted", True), ("forced", True), ("before", "1" * 40)):
            with self.subTest(key=key):
                event = valid_event()
                event[key] = value
                with self.assertRaises(guard.GuardError):
                    guard.event_details(event, valid_env())
        for event_name in ("pull_request", "workflow_dispatch"):
            with self.subTest(event_name=event_name):
                env = valid_env()
                env["GITHUB_EVENT_NAME"] = event_name
                with self.assertRaises(guard.GuardError):
                    guard.event_details(valid_event(), env)
        env = valid_env()
        env["GITHUB_REF"] = "refs/heads/master"
        with self.assertRaises(guard.GuardError):
            guard.event_details(valid_event(), env)

    def test_rejects_invalid_and_inconsistent_versions(self):
        for tag in ("v1", "v1.2", "v1.2.3-rc1", "v01.2.3", "v1.02.3", "v1.2.03", "v1.2.3+meta"):
            with self.subTest(tag=tag):
                event, env = valid_event(), valid_env()
                event["ref"] = env["GITHUB_REF"] = f"refs/tags/{tag}"
                env["GITHUB_REF_NAME"] = tag
                with self.assertRaises(guard.GuardError):
                    guard.event_details(event, env)
        for key, value in (("GITHUB_REF_NAME", "v1.2.4"), ("GITHUB_SHA", "b" * 40)):
            env = valid_env()
            env[key] = value
            with self.assertRaises(guard.GuardError):
                guard.event_details(valid_event(), env)
        for missing in ("head_commit", "after", "forced"):
            event = valid_event()
            del event[missing]
            with self.assertRaises(guard.GuardError):
                guard.event_details(event, valid_env())


class LiveTagTests(unittest.TestCase):
    def test_lightweight_and_annotated_tag(self):
        with mock.patch.object(guard, "json_request", return_value={"object": {"type": "commit", "sha": COMMIT}}):
            guard.check_tag(REPO, "v1.2.3", COMMIT, COMMIT, TOKEN)
        responses = [
            {"object": {"type": "tag", "sha": ANNOTATED}},
            {"object": {"type": "commit", "sha": COMMIT}},
        ]
        with mock.patch.object(guard, "json_request", side_effect=responses):
            guard.check_tag(REPO, "v1.2.3", ANNOTATED, COMMIT, TOKEN)

    def test_rejects_moved_object_even_when_commit_is_unchanged(self):
        with mock.patch.object(guard, "json_request", return_value={"object": {"type": "tag", "sha": "c" * 40}}):
            with self.assertRaises(guard.GuardError):
                guard.check_tag(REPO, "v1.2.3", ANNOTATED, COMMIT, TOKEN)

    def test_rejects_tag_that_does_not_resolve_to_expected_commit(self):
        responses = [
            {"object": {"type": "tag", "sha": ANNOTATED}},
            {"object": {"type": "commit", "sha": "c" * 40}},
        ]
        with mock.patch.object(guard, "json_request", side_effect=responses):
            with self.assertRaises(guard.GuardError):
                guard.check_tag(REPO, "v1.2.3", ANNOTATED, COMMIT, TOKEN)

    def test_real_annotated_git_tag_object_and_commit(self):
        with tempfile.TemporaryDirectory() as temporary:

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", temporary, *args], text=True, stderr=subprocess.DEVNULL
                ).strip()

            git("init", "-q")
            git(
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "test",
            )
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "tag", "-a", "v1.2.3", "-m", "test")
            raw = git("rev-parse", "refs/tags/v1.2.3")
            commit = git("rev-parse", "refs/tags/v1.2.3^{commit}")
            self.assertNotEqual(raw, commit)
            push, context = valid_event(), valid_env()
            push["after"] = raw
            push["head_commit"]["id"] = commit
            for sha in (raw, commit):
                context["GITHUB_SHA"] = sha
                self.assertEqual(guard.event_details(push, context), ("v1.2.3", raw, commit))
            objects = [{"object": {"type": "tag", "sha": raw}}, {"object": {"type": "commit", "sha": commit}}]
            with mock.patch.object(guard, "json_request", side_effect=objects):
                guard.check_tag(REPO, "v1.2.3", raw, commit, TOKEN)


class RegistryTests(unittest.TestCase):
    def check(self, manifest, upload=(202, b"", {"Location": "/v2/example/project/blobs/upload/session"}), cancel=204):
        with mock.patch.object(guard, "json_request", return_value={"token": "registry-token"}) as auth:
            with mock.patch.object(guard, "request", side_effect=[manifest, (cancel, b"")]) as req:
                with mock.patch.object(guard, "request_with_headers", return_value=upload) as probe:
                    guard.check_registry(REPO, "v1.2.3", "actor", TOKEN)
                    return auth.call_args_list, req.call_args_list, probe.call_args_list

    def test_first_package_and_new_version_require_explicit_missing_and_push_access(self):
        for code in ("NAME_UNKNOWN", "MANIFEST_UNKNOWN"):
            with self.subTest(code=code):
                body = ('{"errors":[{"code":"' + code + '"}]}').encode()
                auth, calls, probe = self.check((404, body))
                self.assertIn("pull%2Cpush", auth[0].args[0])
                self.assertIn("/manifests/v1.2.3", calls[0].args[0])
                self.assertEqual(probe[0].kwargs["method"], "POST")
                self.assertEqual(calls[1].kwargs["method"], "DELETE")
                self.assertIn("/blobs/upload/session", calls[1].args[0])

    def test_existing_or_uncertain_versions_fail_closed(self):
        for status, body in (
            (200, b""),
            (401, b""),
            (403, b""),
            (429, b""),
            (500, b""),
            (404, b""),
            (404, b"{}"),
            (404, b'{"errors":[{"code":"DENIED"}]}'),
        ):
            with self.subTest(status=status, body=body), self.assertRaises(guard.GuardError):
                self.check((status, body))

    def test_denied_push_and_unsafe_or_uncancelled_upload_fail_closed(self):
        missing = (404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
        for status in (401, 403, 404, 500):
            with self.subTest(status=status), self.assertRaises(guard.GuardError):
                self.check(missing, upload=(status, b"", {}))
        for location in (
            "",
            "https://other.invalid/upload",
            "/v2/example/project/blobs/uploads/",
            "/v2/example/other/blobs/upload/id",
        ):
            with self.subTest(location=location), self.assertRaises(guard.GuardError):
                self.check(missing, upload=(202, b"", {"Location": location}))
        with self.assertRaises(guard.GuardError):
            self.check(missing, cancel=500)

    def test_rejects_missing_registry_token(self):
        with mock.patch.object(guard, "json_request", return_value={}):
            with self.assertRaises(guard.GuardError):
                guard.check_registry(REPO, "v1.2.3", "actor", TOKEN)


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (SCRIPT.parents[1] / "workflows" / "ci-docker.yml").read_text(encoding="utf-8")
        cls.verify, cls.publish = cls.workflow.split("  publish:\n", 1)

    def test_branch_and_pr_are_read_only_and_run_smoke_tests(self):
        self.assertIn("branches: [master]", self.verify)
        self.assertIn("pull_request:", self.verify)
        self.assertIn("tags: ['v*']", self.verify)
        self.assertIn("python3 scripts/build_image.py", self.verify)
        self.assertIn("--load", self.verify)
        self.assertIn("--smoke-test", self.verify)
        self.assertIn("--cache-from type=gha", self.verify)
        self.assertIn("crazy-max/ghaction-github-runtime@", self.verify)
        self.assertNotIn("docker/build-push-action", self.workflow)
        self.assertNotIn("--push", self.workflow)
        self.assertNotIn("packages: write", self.verify)
        self.assertNotIn("contents: write", self.workflow)
        self.assertEqual(self.workflow.count("packages: write"), 1)

    def test_release_requires_a_new_tag_and_successful_smoke(self):
        self.assertIn("needs: build-and-smoke-test", self.publish)
        for condition in (
            "github.event_name == 'push'",
            "startsWith(github.ref, 'refs/tags/v')",
            "github.event.created == true",
            "github.event.deleted == false",
            "github.event.forced == false",
        ):
            self.assertIn(condition, self.publish)
        self.assertIn("python3 scripts/build_image.py", self.publish)
        self.assertIn("--oci-dir", self.publish)
        self.assertIn("--digest-file", self.publish)
        self.assertIn("--platform linux/amd64,linux/arm64", self.publish)
        self.assertIn("--cache-from type=gha", self.publish)
        self.assertIn("crazy-max/ghaction-github-runtime@", self.publish)
        self.assertIn("release_guard.py tag", self.publish)
        self.assertIn("release_guard.py publish", self.publish)
        self.assertLess(self.publish.index("scripts/build_image.py"), self.publish.index("release_guard.py publish"))
        self.assertLess(self.publish.index("release_guard.py publish"), self.publish.index("imagetools create --tag"))
        self.assertIn('"ghcr.io/$image:$GITHUB_REF_NAME"', self.publish)
        self.assertNotIn("docker/metadata-action", self.publish)
        self.assertNotIn("type=raw,value=latest", self.workflow)


if __name__ == "__main__":
    unittest.main()
