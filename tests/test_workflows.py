"""Workflows use only actions this organization runs, and uv comes from one exact pin.

Shorewood-Analytics allows only GitHub-created actions and actions it owns: any other `uses:` makes
the whole workflow fail at startup. uv is installed by the local `.github/actions/uv` action, which
must assert its exact pin before anything reaches PATH. Static checks only (no network).
"""

import errno
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GITHUB = ROOT / ".github"
ACTION = GITHUB / "actions/uv/action.yml"
LOCAL_UV = "./.github/actions/uv"
# release.yml reuses this repository's own ci.yml (allowed: it is not a third-party action).
LOCAL_CI = "./.github/workflows/ci.yml"
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)", re.MULTILINE)
SHA_PINNED = re.compile(r"^(actions|github)/[\w.-]+(/[\w.-]+)*@[0-9a-f]{40}$")


def test_only_sha_pinned_github_actions_or_local_uv_and_ci():
    files = [*GITHUB.glob("workflows/*.yml"), *GITHUB.glob("actions/*/action.yml")]
    refs = [(p.relative_to(ROOT), ref) for p in files for ref in USES.findall(p.read_text())]
    assert refs
    bad = [
        (p, ref) for p, ref in refs if ref not in (LOCAL_UV, LOCAL_CI) and not SHA_PINNED.match(ref)
    ]
    assert not bad


def test_uv_workflows_install_uv_only_through_the_pinned_action():
    for name in ("ci.yml", "auto-release.yml", "release.yml"):
        text = (GITHUB / "workflows" / name).read_text()
        assert f"uses: {LOCAL_UV}\n" in text, name
        assert "pipx" not in text and "setup-uv" not in text, name


def test_uv_action_installs_the_exact_pin_and_asserts_it_before_path():
    text = ACTION.read_text()
    assert re.search(r'^    default: "\d+\.\d+\.\d+"$', text, re.MULTILINE)
    install = text[text.index("pipx install") : text.index("- name:", text.index("pipx install"))]
    assert 'pipx install --force "uv==$UV_VERSION"' in install
    assert install.index("test ") < install.index("GITHUB_PATH")


def _junk_step_script() -> str:
    """The shell body of ci.yml's "No junk, databases or secrets committed" step."""
    text = (GITHUB / "workflows" / "ci.yml").read_text()
    start = text.index("- name: No junk, databases or secrets committed")
    body = text[text.index("run: |\n", start) + len("run: |\n") :]
    lines = []
    for line in body.splitlines():
        if line.strip() and not line.startswith(" " * 10):
            break
        lines.append(line[10:])
    return "\n".join(lines)


GIT, BASH = shutil.which("git"), shutil.which("bash")


def _run(*args: str, **kwargs) -> subprocess.CompletedProcess:
    # Every argument is a constant from this file or a pytest tmp_path: no untrusted input.
    return subprocess.run(args, **kwargs)  # noqa: S603


# Ignore the developer's global and system git config (signing, hooks) and run the step
# under a UTF-8 locale, as on the runner, so the step's own LC_ALL=C is what is tested.
ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
ENV.update(LANG="C.UTF-8", LC_ALL="C.UTF-8")


def _junk_step(repo: Path, *paths: str) -> subprocess.CompletedProcess:
    assert GIT and BASH
    git = [GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    _run(*git, "init", "-q", check=True, env=ENV)
    for rel in paths:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        try:
            (repo / rel).write_text("x\n")
        except OSError as error:  # APFS/HFS+ refuse names that are not valid UTF-8
            if error.errno not in (errno.EILSEQ, errno.EINVAL):
                raise
            pytest.skip(f"this filesystem cannot store the name {rel!r}")
    _run(*git, "add", "-A", check=True, env=ENV)
    _run(*git, "commit", "-qm", "t", check=True, env=ENV)
    script = "set -e\n" + _junk_step_script()
    # The step echoes raw path bytes, which need not be valid UTF-8.
    out = dict(capture_output=True, text=True, errors="surrogateescape", env=ENV)
    return _run(BASH, "-c", script, cwd=repo, **out)


@pytest.mark.parametrize(
    "path",
    [
        *["ünïcode/.env", 'a"b/.env', "café.sqlite", "x/credentials.json", "db.sqlite-wal"],
        ".netrc",
        "pgdata/PG_VERSION",
        "db/postgres-data/base/1/112",
        "caf\udce9.sqlite",  # the byte name caf\xe9.sqlite: not valid UTF-8, needs LC_ALL=C
    ],
)
def test_junk_step_rejects_quoted_non_ascii_and_listed_secret_names(tmp_path, path):
    """git quotes non-ASCII and '"' paths unless -z is used, which once let them through."""
    result = _junk_step(tmp_path, "ok.txt", path)
    assert result.returncode == 1, result.stdout
    assert "remove from git" in result.stdout


def test_junk_step_passes_a_clean_tree_with_env_example(tmp_path):
    result = _junk_step(tmp_path, "ok.txt", ".env.example", "src/café.py", "docs/pgdata.md")
    assert result.returncode == 0, result.stdout + result.stderr


def _workflow(name: str) -> str:
    return (GITHUB / "workflows" / name).read_text()


def test_tag_releases_run_ci_and_require_the_tag_on_main_before_publishing():
    release = _workflow("release.yml")
    assert f"  ci:\n    uses: {LOCAL_CI}\n" in release
    assert re.search(r"^  release:\n    needs: ci$", release, re.MULTILINE)
    job = release[release.index("  release:\n") : release.index("    steps:")]
    assert not re.search(r"^    if:", job, re.MULTILINE)  # e.g. if: always() would skip ci
    check = (
        "run: git merge-base --is-ancestor HEAD origin/main"
        ' || { echo "::error::$GITHUB_REF_NAME is not on main"; exit 1; }\n'
    )
    on_main = release.index(check)  # exact line: nothing (such as || true) may follow it
    assert on_main < release.index("uv build") < release.index("gh release create")
    assert re.search(r"^  workflow_call:$", _workflow("ci.yml"), re.MULTILINE)


def test_auto_release_only_releases_main_even_when_dispatched():
    text = _workflow("auto-release.yml")
    job = text[text.index("  release:\n") : text.index("    steps:", text.index("  release:\n"))]
    assert re.search(r"^    if: github\.ref == 'refs/heads/main'$", job, re.MULTILINE)


def test_documented_manual_tag_is_annotated():
    """A lightweight tag on a commit auto-release already tagged loses to that newer annotated
    tag, so uv-dynamic-versioning reports the old version and the release check fails."""
    header = _workflow("release.yml").split("\non:", 1)[0]
    assert "git tag -a vX.Y.Z -m vX.Y.Z" in header
    assert "git push --tags" not in header
