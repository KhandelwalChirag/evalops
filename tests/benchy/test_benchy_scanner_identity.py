"""The onboarding recipe must come from what a repo declares, not what it mentions.

The E1d ten-repo sweep onboarded two repos as a *different product* because
``detect_family`` matched a substring anywhere in the repo URL, the directory
name, or the first 4000 characters of the README:

* ``OpenHands/OpenHands`` installed ``opencode-ai@<openhands version>`` (a
  package that never existed at that version) and booted ``opencode``;
* ``aorwall/moatless-tools`` installed its own source and then ran ``mini``.

Both repos only *mentioned* those agents — OpenHands can drive them, moatless
depends on mini-swe-agent — so the sweep installed and ran someone else's
package and reported the repo as BLOCKED. These tests pin the rule: a prose
mention is recorded as a hint and never selects a recipe.
"""

from __future__ import annotations

from pathlib import Path

from benchy.onboarding.scanner import propose_manifest, scan, source_dict


def _repo(root: Path, files: dict[str, str]) -> Path:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


OPENHANDS_README = """# OpenHands

An open platform for software development agents.

Agent Canvas runs the open source OpenHands agent out-of-the-box, but can use
third-party agents such as Claude Code, Codex, Gemini CLI, Pi, and OpenCode.
"""


def test_readme_mention_does_not_select_the_recipe(tmp_path):
    """OpenHands shape: prose naming OpenCode must not install opencode-ai.

    Real metadata at OpenHands/OpenHands@4788dd6: ``package.json`` declares
    ``@openhands/agent-canvas`` v1.49.0 with the ``agent-canvas`` bin, and the
    README says the product "can use third-party agents such as ... OpenCode".
    The sweep read the README, picked the opencode recipe, and pinned
    ``opencode-ai@1.49.0`` — OpenHands' own version, for a package that has no
    such release.
    """
    repo = _repo(
        tmp_path / "OpenHands",
        {
            "README.md": OPENHANDS_README,
            "package.json": (
                '{"name":"@openhands/agent-canvas","version":"1.49.0",'
                '"bin":{"agent-canvas":"bin/agent-canvas.mjs"}}'
            ),
            "bin/agent-canvas.mjs": "#!/usr/bin/env node\n",
        },
    )
    repo_url = "https://github.com/OpenHands/OpenHands"
    inv = scan(repo, repo_url=repo_url)
    payload = propose_manifest(inv, source_dict(repo_url=repo_url, commit="e" * 40))
    manifest = payload["manifest"]

    assert inv.harness_family == "generic"
    assert manifest["metadata"]["harness_family"] == "generic"
    install = manifest["install"]["command"]
    assert "opencode" not in install
    assert "1.49.0" not in install
    assert manifest["metadata"]["install_pin"]["kind"] == "source-commit"
    # The repo's own declared bin is the entrypoint, resolved to the script the
    # checkout provides (`npm install` never links the package's own bin onto
    # PATH — the name alone was the source of one_task's exit 127).
    template = manifest["entrypoint"]["command_template"]
    assert template.split("{instruction}")[0].strip() == "node bin/agent-canvas.mjs"
    # The prose mention is recorded as an unused hint, with the winning signal.
    detection = manifest["metadata"]["detection"]
    assert detection["signal"] == "none"  # no supported harness is declared
    # ...but the repo's own declaration was read and is what stands in its place.
    assert detection["version_declared_by"] == "@openhands/agent-canvas"
    assert "opencode" in detection["prose_hints"]


def test_dependency_mention_does_not_select_the_recipe(tmp_path):
    """moatless shape: a prose mention of mini-swe-agent must not run ``mini``.

    Real metadata at aorwall/moatless-tools@e47eab2: ``pyproject.toml`` declares
    ``moatless`` v0.1.1 and no console script, and the README's only "mini" is
    the model id ``gpt-4o-mini`` next to ``swebench_tools`` — which the old
    ``\\bmini\\b`` + ``"swe"`` matcher read as mini-swe-agent, installing a
    package the repo never mentions and then running ``mini -c mini.yaml``.
    The closing sentence is added by this fixture so the prose-hint path is
    exercised as well; the upstream README never says it.
    """
    repo = _repo(
        tmp_path / "moatless-tools",
        {
            "README.md": (
                "# moatless-tools\n\nTools for SWE agents.\n\n"
                "python3 scripts/run_evaluation.py --model-id gpt-4o-mini-2024-07-18 "
                "--flow swebench_tools\n\n"
                "The reference baseline runs on mini-swe-agent.\n"
            ),
            "pyproject.toml": (
                '[project]\nname = "moatless"\nversion = "0.1.1"\n'
                'dependencies = ["litellm>=1.75"]\n'
            ),
            "moatless/__init__.py": '__version__ = "0.1.1"\n',
        },
    )
    repo_url = "https://github.com/aorwall/moatless-tools"
    inv = scan(repo, repo_url=repo_url)
    payload = propose_manifest(inv, source_dict(repo_url=repo_url, commit="f" * 40))

    assert inv.harness_family == "generic"
    # No console script is declared, so the honest answer is "no entrypoint",
    # not someone else's recipe.
    assert payload["unsupported"] is True
    assert "headless entrypoint" in payload["reason"]
    # The mention is still recorded, as an unused hint.
    assert "mini-swe-agent" in inv.family_prose_hints


def test_declared_identity_selects_the_recipe_and_records_the_signal(tmp_path):
    """The supported products are still detected, by identity rather than prose."""
    opencode = _repo(
        tmp_path / "opencode",
        {
            "README.md": "# opencode\n\nThe AI coding agent, built for the terminal.\n",
            "package.json": '{"name":"opencode","private":true}',
            "packages/opencode/package.json": (
                '{"name":"opencode","version":"1.19.5","bin":{"opencode":"./bin/opencode"}}'
            ),
        },
    )
    inv = scan(opencode, repo_url="https://github.com/sst/opencode")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/sst/opencode", commit="b" * 40)
    )
    detection = payload["manifest"]["metadata"]["detection"]
    assert inv.harness_family == "opencode"
    assert detection["signal"] == "package.json:bin"
    assert detection["identifier"] == "opencode"
    assert detection["prose_hints"] == []

    aider = _repo(
        tmp_path / "aider",
        {
            "README.md": "# aider\n\nAI pair programming in your terminal.\n",
            "pyproject.toml": (
                '[project]\nname = "aider-chat"\n'
                '[project.scripts]\naider = "aider.main:main"\n'
            ),
            "aider/__init__.py": '__version__ = "0.86.2"\n',
        },
    )
    inv = scan(aider, repo_url="https://github.com/Aider-AI/aider")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/Aider-AI/aider", commit="a" * 40)
    )
    detection = payload["manifest"]["metadata"]["detection"]
    assert inv.harness_family == "aider"
    assert detection["signal"] == "pyproject:project.scripts"
    assert detection["identifier"] == "aider"

    mini = _repo(
        tmp_path / "mini-swe-agent",
        {
            "README.md": "# mini-swe-agent\n\nA minimal SWE agent.\n",
            "pyproject.toml": (
                '[project]\nname = "mini-swe-agent"\n'
                '[project.scripts]\nmini = "minisweagent.run.mini:main"\n'
                '[tool.setuptools.dynamic]\nversion = {attr = "minisweagent.__version__"}\n'
            ),
            "src/minisweagent/__init__.py": '__version__ = "2.4.6"\n',
        },
    )
    inv = scan(mini, repo_url="https://github.com/SWE-agent/mini-swe-agent")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/SWE-agent/mini-swe-agent", commit="c" * 40)
    )
    detection = payload["manifest"]["metadata"]["detection"]
    assert inv.harness_family == "mini-swe-agent"
    assert detection["signal"] == "pyproject:project.scripts"
    assert detection["identifier"] == "mini"


def test_foreign_ecosystem_bins_do_not_select_a_recipe(tmp_path):
    """A Rust crate with a ``mini`` binary is not mini-swe-agent.

    No recipe can build a Cargo checkout, so a name that only exists in
    ``Cargo.toml`` would put a pip source install of a Rust repo at the install
    gate — the same failure class as a README mention, one ecosystem over.
    """
    cargo = _repo(
        tmp_path / "cargo-repo",
        {
            "README.md": "# somebody's agent\n",
            "Cargo.toml": (
                '[package]\nname = "somebody"\nversion = "0.1.0"\n\n'
                '[[bin]]\nname = "mini"\npath = "src/main.rs"\n'
            ),
            "src/main.rs": "fn main() {}\n",
        },
    )
    inv = scan(cargo, repo_url="https://github.com/example/somebody")
    assert inv.harness_family == "generic"
    assert inv.family_signal == "none"


def test_slug_and_single_quoted_toml_are_identity(tmp_path):
    """The two weakest declared signals still count, and are recorded."""
    # A checkout with no package metadata falls back to the exact repo slug.
    slug = _repo(tmp_path / "slug-repo", {"README.md": "# opencode\n"})
    inv = scan(slug, repo_url="https://github.com/sst/opencode.git")
    assert inv.harness_family == "opencode"
    assert inv.family_signal == "repo:slug"

    # TOML allows single quotes; a name declared that way is still identity.
    quoted = _repo(
        tmp_path / "quoted-repo",
        {
            "README.md": "# pair programmer\n",
            "pyproject.toml": "[project]\nname = 'aider-chat'\nversion = '0.86.2'\n",
            "aider/__init__.py": "__version__ = '0.86.2'\n",
        },
    )
    inv = scan(quoted, repo_url="https://github.com/example/quoted")
    assert inv.harness_family == "aider"
    assert inv.family_signal == "pyproject:name"

    # A directory that happens to be called opencode is not identity either —
    # the directory name was half of the old haystack.
    folder = _repo(tmp_path / "opencode", {"README.md": "# how to drive opencode\n"})
    inv = scan(folder, repo_url="")
    assert inv.harness_family == "generic"
    assert inv.family_signal == "none"


def test_unquoted_setup_cfg_name_is_identity(tmp_path):
    """setup.cfg is INI: a bare ``name = aider-chat`` still selects the recipe.

    ``_toml_name`` required quotes, and a real setup.cfg never writes them, so
    the ``setup.cfg`` identity signal was dead for every actual checkout: a
    repo declaring ``aider-chat`` in ``[metadata]`` scanned as ``generic`` and
    was refused as "no headless entrypoint" instead of getting the aider
    recipe.  Quoted values and inline comments read the same way.
    """
    repo = _repo(
        tmp_path / "legacy-setup-cfg",
        {
            "README.md": "# pair programmer\n",
            "setup.cfg": "[metadata]\nname = aider-chat\nversion = 0.86.2\n",
            "aider/__init__.py": '__version__ = "0.86.2"\n',
        },
    )
    repo_url = "https://github.com/example/legacy-aider"
    inv = scan(repo, repo_url=repo_url)
    payload = propose_manifest(inv, source_dict(repo_url=repo_url, commit="d" * 40))
    detection = payload["manifest"]["metadata"]["detection"]

    assert inv.harness_family == "aider"
    assert inv.family_signal == "setup.cfg:name"
    assert inv.family_identifier == "aider-chat"
    assert detection["signal"] == "setup.cfg:name"
    assert detection["identifier"] == "aider-chat"
    assert payload.get("unsupported") is not True
    assert payload["manifest"]["install"]["kind"] == "pip"

    # A quoted value with a trailing comment is the same identity, not a
    # different (or empty) one.
    quoted = _repo(
        tmp_path / "quoted-setup-cfg",
        {
            "README.md": "# pair programmer\n",
            "setup.cfg": '[metadata]\nname = "aider-chat"  # distribution name\n',
            "aider/__init__.py": '__version__ = "0.86.3"\n',
        },
    )
    inv = scan(quoted, repo_url="https://github.com/example/quoted-aider")
    assert inv.harness_family == "aider"
    assert inv.family_signal == "setup.cfg:name"
    assert inv.family_identifier == "aider-chat"

    # The TOML path is untouched: a bare (invalid-TOML) pyproject name is still
    # not identity, so reading INI values did not loosen pyproject parsing.
    pyproject_bare = _repo(
        tmp_path / "bare-pyproject",
        {
            "README.md": "# pair programmer\n",
            "pyproject.toml": "[project]\nname = aider-chat\nversion = 0.86.2\n",
        },
    )
    inv = scan(pyproject_bare, repo_url="https://github.com/example/bare-pyproject")
    assert inv.harness_family == "generic"
    assert inv.family_signal == "none"


def test_foreign_declared_version_is_never_pinned_as_a_third_party_package(tmp_path):
    """An exact-package pin needs a version the repo itself declares for that package."""
    repo = _repo(
        tmp_path / "opencode-fork",
        {
            "README.md": "# opencode fork\n\nWraps opencode.\n",
            "package.json": '{"name":"someone-else-agent","version":"0.58.0"}',
        },
    )
    repo_url = "https://github.com/someone-else/opencode"
    inv = scan(repo, repo_url=repo_url)
    payload = propose_manifest(inv, source_dict(repo_url=repo_url, commit="1" * 40))

    assert payload["unsupported"] is True
    reason = payload["reason"]
    assert "opencode-ai" in reason
    assert "someone-else-agent" in reason


def test_conflicting_declared_identities_name_the_conflict(tmp_path):
    """Two declared identities must fail closed instead of picking one recipe."""
    repo = _repo(
        tmp_path / "both",
        {
            "README.md": "# both\n\nTwo agents in one repo.\n",
            "pyproject.toml": '[project]\nname = "aider-chat"\nversion = "0.86.2"\n',
            "package.json": '{"name":"opencode","version":"1.19.5"}',
        },
    )
    repo_url = "https://github.com/example/both"
    inv = scan(repo, repo_url=repo_url)
    payload = propose_manifest(inv, source_dict(repo_url=repo_url, commit="2" * 40))

    assert payload["unsupported"] is True
    assert "aider" in payload["reason"]
    assert "opencode" in payload["reason"]
