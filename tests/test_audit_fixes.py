"""Regressions for floods, lost reports and unwanted pings."""

import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import textwrap
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

from repo_rat import cli
from repo_rat.config import load_config
from repo_rat.delivery import DeliveryError, DeliveryRouter
from repo_rat.models import Judgment
from repo_rat.runner import RepoRat
from repo_rat.state import StateStore
from test_actions_regressions import WORKFLOW, _Response
from test_runner import FakeGitHub, FakeJudge, make_config, make_release


APPROVED = Judgment(True, "Big release.", "major")


def rate_limited(seconds):
    headers = Message()
    headers["Retry-After"] = str(seconds)
    return urllib.error.HTTPError(
        "https://discord.test/secret", 429, "Too Many Requests", headers, io.BytesIO()
    )


class ScriptedDiscord:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.payloads = []

    def __call__(self, request, *, timeout=None):
        outcome = self.outcomes.pop(0) if self.outcomes else 204
        if isinstance(outcome, Exception):
            raise outcome
        self.payloads.append(json.loads(request.data))
        return _Response(outcome)


class TemporaryStateCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state_path = self.root / "state.db"

    def rat(self, state, github, repositories=("acme/tool",), starred=None, delivery=None):
        self.judge = FakeJudge({str(i): APPROVED for i in range(10)})
        config = make_config(repositories, self.state_path, starred)
        delivery = delivery or DeliveryRouter(None, config.local_log_path)
        return RepoRat(config, github, state, self.judge, delivery)


class BaselineTests(TemporaryStateCase):
    def test_interrupted_first_poll_does_not_report_history_later(self):
        github = FakeGitHub({"acme/tool": [make_release()]})
        with StateStore(self.state_path) as state:
            state.connection.execute(
                "CREATE TRIGGER die BEFORE INSERT ON repository_baselines "
                "BEGIN SELECT RAISE(ABORT, 'power cut'); END"
            )
            with self.assertRaises(sqlite3.Error):
                self.rat(state, github).poll("normal")
            state.connection.execute("DROP TRIGGER die")

        with StateStore(self.state_path) as state:
            summary = self.rat(state, github).poll("normal")

        self.assertEqual((summary.seeded, summary.reported), (1, 0))

    def test_same_repository_in_two_spellings_is_reported_once(self):
        old, new = make_release(), make_release(release_id="2")
        github = FakeGitHub({"Acme/Tool": [old], "acme/tool": [old]})
        github.public_starred = ["acme/tool"]
        with StateStore(self.state_path) as state:
            rat = self.rat(state, github, ("Acme/Tool",), "octocat")
            rat.poll("normal")
            github.releases_by_repository = {"Acme/Tool": [new], "acme/tool": [new]}
            github.release_calls.clear()
            rat.poll("normal")
        self.assertEqual(github.release_calls, ["Acme/Tool"])

    def test_config_drops_a_repository_listed_in_two_spellings(self):
        path = self.root / "config.json"
        path.write_text('{"repositories": ["Acme/Tool", "acme/tool"]}')
        self.assertEqual(load_config(path).repositories, ("Acme/Tool",))


class CompactionTests(TemporaryStateCase):
    def test_finished_notes_are_dropped_and_backfill_still_judges_real_notes(self):
        notes = "Breaking change. " * 500
        release = make_release(body=notes)
        github = FakeGitHub({"acme/tool": [release]})
        with StateStore(self.state_path) as state:
            rat = self.rat(state, github)
            rat.poll("normal")
            self.assertEqual(state.get_releases("acme/tool")[0].body, "")

            judged = []
            original = self.judge.judge
            self.judge.judge = lambda item: (judged.append(item.body), original(item))[1]
            self.assertEqual(rat.poll("backfill").reported, 1)
            self.assertEqual(judged, [notes])

            self.assertEqual(rat.poll("normal").reported, 0)
            self.assertEqual(state.get_releases("acme/tool")[0].body, "")

    def test_notes_of_an_undelivered_report_are_kept(self):
        github = FakeGitHub({"acme/tool": []})
        failing = DeliveryRouter("https://discord.test/x", self.root / "log", ScriptedDiscord(500))
        with StateStore(self.state_path) as state:
            rat = self.rat(state, github, delivery=failing)
            rat.poll("normal")
            github.releases_by_repository["acme/tool"] = [make_release(body="Notes")]
            rat.poll("normal")
            self.assertEqual(state.get_releases("acme/tool")[0].body, "Notes")


class DiscordTests(TemporaryStateCase):
    def deliver(self, discord, **release):
        sleeps = []
        router = DeliveryRouter(
            "https://discord.test/secret", self.root / "log", discord, sleeps.append
        )
        # The router reads only fields that both release types share.
        router.deliver(make_release(**release), APPROVED)
        return sleeps

    def test_release_text_cannot_ping_the_server(self):
        discord = ScriptedDiscord()
        self.deliver(discord, name="@everyone look")
        self.assertEqual(discord.payloads[0]["allowed_mentions"], {"parse": []})

    def test_waits_out_a_short_rate_limit(self):
        discord = ScriptedDiscord(rate_limited(0.5), rate_limited(2), 204)
        self.assertEqual(self.deliver(discord), [0.5, 2.0])
        self.assertEqual(len(discord.payloads), 1)

    def test_leaves_a_long_or_endless_rate_limit_to_the_next_poll(self):
        for outcomes in ([rate_limited(600)], [rate_limited(1) for _ in range(9)]):
            with self.assertRaisesRegex(DeliveryError, "HTTP 429"):
                self.deliver(ScriptedDiscord(*outcomes))

    def test_link_survives_an_oversized_release_name(self):
        discord = ScriptedDiscord()
        self.deliver(discord, name="n" * 5_000)
        content = discord.payloads[0]["content"]
        self.assertLess(len(content), 2_000)
        self.assertTrue(content.endswith(make_release().html_url))
        self.assertIn("Big release.", content)


class ErrorOutputTests(TemporaryStateCase):
    def test_errors_are_named_on_standard_error(self):
        config = self.root / "config.json"
        config.write_text('{"repositories": ["acme/gone"], "llm": {"enabled": false}}')
        stderr = io.StringIO()

        def not_found(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), io.BytesIO())

        with mock.patch.object(cli, "GitHubClient", lambda token: cli_client(not_found)):
            code = cli.main(["--config", str(config)], stdout=io.StringIO(), stderr=stderr)
        self.assertEqual(code, 0)
        self.assertIn("acme/gone: GitHub request failed with HTTP 404", stderr.getvalue())


def cli_client(opener):
    from repo_rat.github import GitHubClient

    return GitHubClient(opener=opener)


class PersistStepTests(TemporaryStateCase):
    def git(self, *arguments, cwd):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
            cwd=cwd, check=True, capture_output=True, text=True,
        ).stdout

    def test_saves_state_even_when_main_moved_during_the_poll(self):
        script = textwrap.dedent(
            re.search(
                r"name: Persist state database.*?run: \|\n(.*)\Z",
                WORKFLOW.read_text(encoding="utf-8"),
                re.DOTALL,
            ).group(1)
        )
        remote = self.root / "remote.git"
        self.git("init", "--bare", "-b", "main", str(remote), cwd=self.root)
        runner, other = self.root / "runner", self.root / "other"
        self.git("clone", str(remote), str(runner), cwd=self.root)
        (runner / "README").write_text("x")
        self.git("checkout", "-B", "main", cwd=runner)
        self.git("add", ".", cwd=runner)
        self.git("commit", "-m", "first", cwd=runner)
        self.git("push", "origin", "main", cwd=runner)
        self.git("clone", str(remote), str(other), cwd=self.root)
        self.git("commit", "--allow-empty", "-m", "someone else", cwd=other)
        self.git("push", "origin", "HEAD:main", cwd=other)
        with StateStore(runner / "state.db"):
            pass

        env = {"PATH": os.environ["PATH"], "GITHUB_REF_NAME": "main", "HOME": str(self.root)}
        subprocess.run(["bash", "-e", "-c", script], cwd=runner, env=env, check=True, capture_output=True)

        files = self.git("ls-tree", "--name-only", "main", cwd=remote)
        self.assertIn("state.db", files)
        self.assertIn("someone else", self.git("log", "--format=%s", "main", cwd=remote))


if __name__ == "__main__":
    unittest.main()
