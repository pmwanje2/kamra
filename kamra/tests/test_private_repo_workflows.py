"""Siteless checks: deploy-smoke, release and install.sh work when this repository is private.

A private repository refuses anonymous git reads. The workflows must therefore build from
the checkout they already have, and use only the workflow's own token, and only through a
credential input or the environment: never in a URL, a build argument or a git remote.
"""

import json
import os
import re
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
INSTALLER = ROOT / "deploy/install.sh"
FILES = ("deploy-smoke.yml", "release.yml")
SOURCE_IN_IMAGE = "/opt/kamra-src/kamra"
TOKEN_MARKER = "not-a-real-credential"

CONTAINERFILE = """\
FROM frappe/build:version-16 AS builder
USER frappe
RUN --mount=type=secret,id=apps_json,target=/opt/frappe/apps.json,uid=1000,gid=1000 \\
  bench init --apps_path=/opt/frappe/apps.json /home/frappe/frappe-bench
FROM frappe/base:version-16 AS backend
COPY --from=builder /home/frappe/frappe-bench /home/frappe/frappe-bench
"""


def code_lines(name: str) -> list[tuple[int, str]]:
	"""Numbered workflow lines without the ones that are only a comment."""
	lines = (WORKFLOWS / name).read_text(encoding="utf-8").splitlines()
	return [(n, line) for n, line in enumerate(lines, 1) if not line.lstrip().startswith("#")]


def job(name: str, job_id: str) -> str:
	text = (WORKFLOWS / name).read_text(encoding="utf-8")
	return re.split(r"\n  (?=[a-z][\w-]*:\n)", text.split(f"\n  {job_id}:\n", 1)[1], maxsplit=1)[0]


def steps(name: str, job_id: str) -> list[str]:
	return re.split(r"\n      - ", "\n" + job(name, job_id).split("    steps:\n", 1)[1])[1:]


def step(name: str, job_id: str, title: str) -> str:
	return next(s for s in steps(name, job_id) if s.startswith(f"name: {title}\n"))


def script(step_text: str, tag: str) -> str:
	body = textwrap.dedent(step_text.split("run: |\n", 1)[1])
	return body.replace("${{ steps.tag.outputs.tag }}", tag)


def run(argv: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
	return subprocess.run(
		argv,
		cwd=cwd,
		env=env,
		stdin=subprocess.DEVNULL,
		capture_output=True,
		text=True,
		check=False,
		timeout=60,
	)


class Sandbox(unittest.TestCase):
	def setUp(self):
		work = tempfile.TemporaryDirectory()
		self.addCleanup(work.cleanup)
		self.work = Path(work.name).resolve()
		self.bin = self.work / "bin"
		self.bin.mkdir()
		self.env = {
			"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
			"HOME": str(self.work),
			"GIT_CONFIG_GLOBAL": os.devnull,
			"GIT_CONFIG_NOSYSTEM": "1",
			"GIT_TERMINAL_PROMPT": "0",
		}

	def stub(self, name: str, body: str) -> None:
		path = self.bin / name
		path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
		path.chmod(path.stat().st_mode | stat.S_IXUSR)

	def git(self, repo: Path, *args: str) -> str:
		argv = ["git", "-C", str(repo), "-c", "user.name=CI", "-c", "user.email=ci@example.test", *args]
		result = run(argv, self.work, self.env)
		self.assertEqual(result.returncode, 0, result.stderr)
		return result.stdout.strip()

	def commit(self, repo: Path, files: dict[str, str]) -> str:
		if not repo.exists():
			repo.mkdir(parents=True)
			self.git(repo, "init", "-q")
		for name, content in files.items():
			path = repo / name
			path.parent.mkdir(parents=True, exist_ok=True)
			path.write_text(content, encoding="utf-8")
		self.git(repo, "add", "-A")
		self.git(repo, "commit", "-q", "-m", "fixture")
		return self.git(repo, "rev-parse", "HEAD")


class TestWorkflowSource(unittest.TestCase):
	def test_this_repository_is_never_fetched_anonymously(self):
		"""Only public upstream projects may be cloned by URL; this repository comes from the checkout."""
		for name in FILES:
			with self.subTest(workflow=name):
				found = [
					f"{name}:{n}"
					for n, line in code_lines(name)
					for target in re.findall(
						r"https?://(?:[^/\s\"']*@)?(?:raw\.githubusercontent|github)\.com/(\S+)", line
					)
					if not target.startswith("frappe/")
				]
				self.assertEqual(found, [])

	def test_checkouts_used_for_a_build_keep_no_credentials(self):
		for name, job_id in (("deploy-smoke.yml", "install"), ("release.yml", "docker")):
			with self.subTest(workflow=name):
				own = [
					s
					for s in steps(name, job_id)
					if "uses: actions/checkout@" in s and "repository: frappe/" not in s
				]
				self.assertEqual(len(own), 1, "the build job must check this repository out once")
				self.assertRegex(own[0], r"\n\s+persist-credentials: false\b")

	def test_the_token_stays_out_of_urls_build_arguments_and_git_config(self):
		allowed = re.compile(
			r"^\s*(GH_TOKEN|password): \$\{\{ (secrets\.GITHUB_TOKEN|github\.token) \}\}$|--password-stdin$"
		)
		for name in FILES:
			with self.subTest(workflow=name):
				text = "\n".join(line for _, line in code_lines(name))
				self.assertNotRegex(
					text, r"https?://[^/\s\"']*@|x-access-token|extraheader|git remote|credential\.helper"
				)
				loose = [
					f"{name}:{n}"
					for n, line in code_lines(name)
					if re.search(r"GITHUB_TOKEN|github\.token", line) and not allowed.search(line)
				]
				self.assertEqual(loose, [])
				for block in re.findall(r"\n( +)build-args: \|\n((?:\1 +.*\n)+)", text):
					self.assertNotRegex(block[1], r"(?i)token|secrets\.")

	def test_no_secret_is_added(self):
		expected = {
			"deploy-smoke.yml": {"GITHUB_TOKEN"},
			"release.yml": {"GITHUB_TOKEN", "DEPLOY_HOST", "DEPLOY_USER", "DEPLOY_SSH_KEY"},
		}
		for name, names in expected.items():
			with self.subTest(workflow=name):
				text = (WORKFLOWS / name).read_text(encoding="utf-8")
				self.assertEqual(set(re.findall(r"secrets\.(\w+)", text)), names)


class TestReleaseTagLookup(Sandbox):
	"""The "Image tags" step, run against a repository that refuses anonymous git reads."""

	TAGS = ("v2.9.9", "v2.10.0", "v2.10.1-rc.1", "v2.6.1")

	def image_tags(self, tag: str, *, lookup_works: bool = True):
		text = step("release.yml", "docker", "Image tags")
		refs = "\\n".join(f"refs/tags/{t}" for t in self.TAGS)
		self.stub("git", "echo 'fatal: could not read Username' >&2; exit 128")
		self.stub(
			"gh", f"[ -n \"${{GH_TOKEN:-}}\" ] || exit 4\nprintf '{refs}\\n'" if lookup_works else "exit 1"
		)
		output = self.work / "output"
		output.write_text("", encoding="utf-8")
		env = {**self.env, "TAG": tag, "REPO": "example/example", "GITHUB_OUTPUT": str(output)}
		if re.search(r"\n\s+GH_TOKEN: \$\{\{ (secrets\.GITHUB_TOKEN|github\.token) \}\}", text):
			env["GH_TOKEN"] = TOKEN_MARKER
		result = run(["bash", "-e", "-c", script(text, tag)], self.work, env)
		self.assertNotIn(TOKEN_MARKER, result.stdout + result.stderr + output.read_text(encoding="utf-8"))
		published = re.findall(r"^ghcr\.io/\S+:(\S+)$", output.read_text(encoding="utf-8"), re.M)
		return result, published

	def test_the_newest_release_moves_stable_and_latest(self):
		result, published = self.image_tags("v2.10.0")
		self.assertEqual(result.returncode, 0, result.stderr)
		self.assertEqual(published, ["v2.10.0", "stable", "latest"])

	def test_an_older_release_does_not_move_them(self):
		result, published = self.image_tags("v2.9.9")
		self.assertEqual(result.returncode, 0, result.stderr)
		self.assertEqual(published, ["v2.9.9"])
		self.assertIn("(v2.10.0)", result.stdout)

	def test_a_failed_lookup_stops_the_release(self):
		"""Not knowing the newest release must not look like "this is not the newest release"."""
		result, published = self.image_tags("v2.10.0", lookup_works=False)
		self.assertNotEqual(result.returncode, 0)
		self.assertEqual(published, [])


class TestReleaseBuildSource(Sandbox):
	"""The release image is built from the checked-out tag."""

	def run_step(self, title: str, containerfile: str = CONTAINERFILE):
		layered = self.work / "images/layered"
		layered.mkdir(parents=True, exist_ok=True)
		(layered / "Containerfile").write_text(containerfile, encoding="utf-8")
		text = step("release.yml", "docker", title)
		return run(["bash", "-e", "-c", script(text, "v2.10.0")], self.work, {**self.env, "TAG": "v2.10.0"})

	def test_the_release_tag_is_checked_out_and_passed_to_the_build(self):
		text = job("release.yml", "docker")
		self.assertRegex(text, r"\n\s+ref: refs/tags/\$\{\{ steps\.tag\.outputs\.tag \}\}\n")
		self.assertRegex(text, r"\n\s+build-contexts: \|\n\s+kamra-src=\./kamra-src\n")
		# The frappe_docker checkout cleans the workspace, so it has to come first.
		self.assertLess(text.index("repository: frappe/frappe_docker"), text.index("path: kamra-src"))

	def test_apps_json_points_at_the_copied_source(self):
		result = self.run_step("Write apps.json")
		self.assertEqual(result.returncode, 0, result.stderr)
		apps = json.loads((self.work / "apps.json").read_text(encoding="utf-8"))
		self.assertEqual(apps[0]["url"], "https://github.com/frappe/payments")
		self.assertEqual(apps[1:], [{"url": SOURCE_IN_IMAGE, "branch": "v2.10.0"}])

	def test_the_source_is_copied_into_the_builder_stage_only(self):
		title = "Select the approval middleware for images that provide it"
		result = self.run_step(title)
		self.assertEqual(result.returncode, 0, result.stderr)
		built = (self.work / "Containerfile.kamra").read_text(encoding="utf-8")
		copy = f"COPY --from=kamra-src --chown=frappe:0 . {SOURCE_IN_IMAGE}\n"
		self.assertEqual(built.count(copy), 1)
		self.assertLess(built.index(copy), built.index("RUN --mount=type=secret,id=apps_json"))
		self.assertGreater(built.index(copy), built.index("USER frappe"))
		self.assertIn("GUNICORN_CMD_ARGS", built)

		result = self.run_step(title, "FROM scratch\n")
		self.assertNotEqual(
			result.returncode, 0, "an unknown Containerfile must fail, not build without the source"
		)


class TestInstallerLocalSource(Sandbox):
	"""install.sh build mode with KAMRA_GIT_URL set to a local checkout."""

	def setUp(self):
		super().setUp()
		self.calls = self.work / "docker-calls"
		self.calls.write_text("", encoding="utf-8")
		self.stub("docker", f"printf '%s\\n' \"$*\" >> '{self.calls}'")
		for name in ("fallocate", "dd", "mkswap", "swapon"):
			self.stub(name, "exit 1")
		upstream = self.work / "frappe_docker"
		ref = self.commit(upstream, {"images/layered/Containerfile": CONTAINERFILE})
		self.source = self.work / "checkout"
		self.head = self.commit(self.source, {"kamra/__init__.py": '__version__ = "1.0.0"\n'})
		# What actions/checkout leaves behind when it keeps its credentials.
		self.git(self.source, "config", "http.https://github.com/.extraheader", TOKEN_MARKER)
		self.install_dir = self.work / "install"
		self.env.update(
			INSTALL_DIR=str(self.install_dir),
			FRAPPE_DOCKER_REPO=str(upstream),
			FRAPPE_DOCKER_REF=ref,
			KAMRA_BUILD="1",
		)

	def install(self, mode: str, **env: str) -> subprocess.CompletedProcess:
		self.calls.write_text("", encoding="utf-8")
		return run(["bash", str(INSTALLER), mode], self.work, {**self.env, **env})

	def builds(self) -> list[str]:
		return [c for c in self.calls.read_text(encoding="utf-8").splitlines() if c.startswith("build ")]

	def apps(self) -> list[dict]:
		return json.loads((self.install_dir / "apps.json").read_text(encoding="utf-8"))

	def assert_built_from(self, commit: str) -> None:
		builds = self.builds()
		self.assertEqual(len(builds), 1)
		context = re.search(r"--build-context kamra-src=(\S+)", builds[0])
		self.assertIsNotNone(context, "the checkout is not passed to the build")
		app = self.apps()[1]
		self.assertEqual(app["url"], SOURCE_IN_IMAGE)
		# bench takes the app name from the working tree and crashes without one.
		self.assertEqual(self.git(context[1], "rev-parse", "--is-bare-repository"), "false")
		# Same clone bench runs inside the build.
		clone = Path(tempfile.mkdtemp(dir=self.work)) / "kamra"
		self.git(
			self.work,
			"clone",
			"-q",
			context[1],
			str(clone),
			"--branch",
			app["branch"],
			"--origin",
			"upstream",
		)
		self.assertEqual(self.git(clone, "rev-parse", "HEAD"), commit)
		containerfile = (self.install_dir / "frappe_docker/Containerfile.kamra").read_text(encoding="utf-8")
		copy = f"COPY --from=kamra-src --chown=frappe:0 . {SOURCE_IN_IMAGE}\n"
		self.assertEqual(containerfile.count(copy), 1)
		self.assertLess(
			containerfile.index(copy), containerfile.index("RUN --mount=type=secret,id=apps_json")
		)

	def test_builds_the_checked_out_commit(self):
		for env in ({}, {"KAMRA_BRANCH": "HEAD"}):
			with self.subTest(env=env):
				result = self.install("build", KAMRA_GIT_URL=str(self.source), **env)
				self.assertEqual(result.returncode, 0, result.stderr)
				self.assert_built_from(self.head)

	def test_checkout_credentials_are_not_copied_or_printed(self):
		result = self.install("build", KAMRA_GIT_URL=str(self.source))
		self.assertEqual(result.returncode, 0, result.stderr)
		self.assertTrue((self.install_dir / "kamra-src").is_dir(), "no local source was prepared")
		self.assertNotIn(TOKEN_MARKER, result.stdout + result.stderr + self.calls.read_text(encoding="utf-8"))
		for path in self.install_dir.rglob("*"):
			if path.is_file():
				self.assertNotIn(TOKEN_MARKER.encode(), path.read_bytes(), path.name)

	def test_update_takes_the_new_commit_and_a_plain_update_still_builds(self):
		source = {"KAMRA_GIT_URL": str(self.source)}
		self.assertEqual(self.install("build", **source).returncode, 0)
		(self.install_dir / "kamra.env").write_text(
			"DB_PASSWORD=x\nCUSTOM_TAG=local\nFRAPPE_SITE_NAME_HEADER=site.example.test\n", encoding="utf-8"
		)
		newer = self.commit(self.source, {"kamra/__init__.py": '__version__ = "1.0.1"\n'})
		for env in (source, {**source, "KAMRA_BRANCH": "HEAD"}, {}):
			with self.subTest(env=sorted(env)):
				result = self.install("update", **env)
				self.assertEqual(result.returncode, 0, result.stderr)
				self.assert_built_from(newer)

	def test_a_path_that_is_not_a_checkout_is_refused(self):
		(self.work / "empty").mkdir()
		for path in (self.work / "empty", self.work / "missing"):
			with self.subTest(path=path.name):
				result = self.install("build", KAMRA_GIT_URL=str(path))
				self.assertNotEqual(result.returncode, 0)
				self.assertEqual(self.builds(), [])

	def test_a_url_is_still_cloned_by_the_build(self):
		result = self.install("build", KAMRA_GIT_URL="https://example.test/fork", KAMRA_BRANCH="topic")
		self.assertEqual(result.returncode, 0, result.stderr)
		self.assertEqual(self.apps()[1], {"url": "https://example.test/fork", "branch": "topic"})
		self.assertNotIn("--build-context", self.builds()[0])
		containerfile = (self.install_dir / "frappe_docker/Containerfile.kamra").read_text(encoding="utf-8")
		self.assertNotIn("kamra-src", containerfile)


if __name__ == "__main__":
	unittest.main()
