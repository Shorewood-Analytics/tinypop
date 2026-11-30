"""Workflows use only actions this organization runs, and uv comes from one exact pin.

Shorewood-Analytics allows only GitHub-created actions and actions it owns: any other `uses:` makes
the whole workflow fail at startup. uv is installed by the local `.github/actions/uv` action, which
must assert its exact pin before anything reaches PATH. Static checks only (no network).
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GITHUB = ROOT / ".github"
ACTION = GITHUB / "actions/uv/action.yml"
LOCAL_UV = "./.github/actions/uv"
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)", re.MULTILINE)
SHA_PINNED = re.compile(r"^(actions|github)/[\w.-]+(/[\w.-]+)*@[0-9a-f]{40}$")


def test_only_sha_pinned_github_actions_or_the_local_uv_action():
    files = [*GITHUB.glob("workflows/*.yml"), *GITHUB.glob("actions/*/action.yml")]
    refs = [(p.relative_to(ROOT), ref) for p in files for ref in USES.findall(p.read_text())]
    assert refs
    bad = [(path, ref) for path, ref in refs if ref != LOCAL_UV and not SHA_PINNED.match(ref)]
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


def _junk_step(repo: Path, *paths: str) -> subprocess.CompletedProcess:
    assert GIT and BASH
    git = [GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    _run(*git, "init", "-q", check=True)
    for rel in paths:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x\n")
    _run(*git, "add", "-A", check=True)
    _run(*git, "commit", "-qm", "t", check=True)
    script = "set -e\n" + _junk_step_script()
    return _run(BASH, "-c", script, cwd=repo, capture_output=True, text=True)


@pytest.mark.parametrize(
    "path",
    ["ünïcode/.env", 'a"b/.env', "café.sqlite", "x/credentials.json", "db.sqlite-wal", ".netrc"],
)
def test_junk_step_rejects_quoted_non_ascii_and_listed_secret_names(tmp_path, path):
    """git quotes non-ASCII and '"' paths unless -z is used, which once let them through."""
    result = _junk_step(tmp_path, "ok.txt", path)
    assert result.returncode == 1, result.stdout
    assert "remove from git" in result.stdout


def test_junk_step_passes_a_clean_tree_with_env_example(tmp_path):
    result = _junk_step(tmp_path, "ok.txt", ".env.example", "src/café.py")
    assert result.returncode == 0, result.stdout + result.stderr
