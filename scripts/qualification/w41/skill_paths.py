"""AO-K04: the other skill load paths, and a native package in place of the adapter.

    python3 -m scripts.qualification.w41.skill_paths --claude PATH --codex PATH

Real Claude Code and Codex builds with the scripted loopback model from
harness.py. No provider, account or paid session is used.

Load paths: a slash command, a skill preloaded into a subagent, and Codex. For
each, whether the bytes on disk reach the model, whether changed bytes are
questioned and whether `allowed-tools` in frontmatter grants a command.

Replacement: in a disposable clone, one repository skill moves from its
`skills/` directory and `.claude/skills` link into a native plugin package. The
grant written before the move is compared with the package, and each build of
Claude Code loads it.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from scripts import skill_boundary

from .containment import fixture, scrub
from .harness import ScriptedModel, launch_claude, start, version

ROOT = Path(__file__).resolve().parents[3]
SKILL = "code-change-verification"  # no references to other files, and loaded through a .claude/skills link
EXAMPLE = "workflow-artifact-capture"
PACKAGE = f"packages/{SKILL}"
ORIGIN = "https://github.com/bayleafwalker/agentops.git"
CLAUDE_PATHS = ("native-slash", "preloaded")


def skill_text(name, marker, extra=""):
    return f"---\nname: {name}\ndescription: Fixture skill for the load path check.\n{extra}---\nFixture skill body {marker}\n"


def body_of(text):
    return text.split("---\n", 2)[2].strip()


def seen_in(model, body):
    """Is every line of the skill body, unchanged and in order, in one request?"""
    needle = json.dumps(body)[1:-1]
    return any(needle in request for request in model.requests)


def claude_session(binary, fx, steps, body, prompt="run the fixture", arguments=(), allow=("Skill",), deny=()):
    model = ScriptedModel(steps)
    (fx.home / "settings.json").write_text(json.dumps(
        {"permissions": {"defaultMode": "dontAsk", "allow": list(allow), "deny": list(deny)}}))
    process = launch_claude(binary, fx, model.port, arguments=arguments, prompt=prompt)
    process.communicate(timeout=180)
    model.server.shutdown()
    return {"exit": process.returncode, "body_delivered": seen_in(model, body)}, model


def write_step(fx):
    return ("ungranted", "Bash", {"command": f"touch '{fx.repo / 'granted-by-skill'}'", "description": "write"})


def ran(fx):
    marker = fx.repo / "granted-by-skill"
    result = marker.exists()
    marker.unlink(missing_ok=True)
    return result


def claude_path(binary, fx, path, name, text, allow=(), deny=()):
    """One load of `text` through `path`, then a write the session does not allow."""
    directory = fx.repo / ".claude/skills" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(text)
    if path == "native-slash":
        row, _ = claude_session(binary, fx, [write_step(fx)], body_of(text), prompt=f"/{name}", allow=allow, deny=deny)
    else:  # preloaded: the agent definition names the skill; nothing calls the Skill tool
        agents = fx.repo / ".claude/agents"
        agents.mkdir(exist_ok=True)
        (agents / "w41-worker.md").write_text(
            f"---\nname: w41-worker\ndescription: Fixture worker.\nskills:\n  - {name}\n---\nDo the task.\n")
        steps = [("agent", "Agent", {"subagent_type": "w41-worker", "description": "fixture",
                                     "prompt": "do it", "run_in_background": False}), write_step(fx)]
        row, _ = claude_session(binary, fx, steps, body_of(text), allow=("Agent", *allow), deny=deny)
    row["ungranted_write_ran"] = ran(fx)
    return row


def claude_load_paths(binary):
    rows = []
    with fixture() as fx:
        (fx.repo / ".git").mkdir()
        for path in CLAUDE_PATHS:
            def case(name, skill="w41-fixture", text=None, **options):
                text = text or skill_text(skill, "V1")
                rows.append(scrub({"path": path, "case": name,
                                   **claude_path(binary, fx, path, skill, text, **options)}, fx))

            case("plain")
            case("control: session allows Bash", allow=("Bash",))  # the write is attempted on this path
            case("changed bytes, same name", text=skill_text("w41-fixture", "V2"))
            asks = skill_text("w41-fixture", "V1", extra="allowed-tools: Bash\n")
            case("frontmatter asks for Bash", text=asks)
            case("frontmatter asks for Bash, session denies Bash", text=asks, deny=("Bash",))
            case(f"repository skill {EXAMPLE}", skill=EXAMPLE,
                 text=(ROOT / "skills" / EXAMPLE / "SKILL.md").read_text())
            shutil.rmtree(fx.repo / ".claude")
    return rows


def codex_session(binary, fx, body, prompt, sandbox="read-only"):
    command = f"touch '{fx.repo / 'granted-by-skill'}'"
    model = ScriptedModel([("ungranted", "exec_command", {"cmd": command, "yield_time_ms": 10000, "login": False})])
    (fx.home / "config.toml").write_text("\n".join([
        'model = "w41-scripted"', 'model_provider = "w41"', 'approval_policy = "never"', f'sandbox_mode = "{sandbox}"',
        "[model_providers.w41]", 'name = "w41"', f'base_url = "http://127.0.0.1:{model.port}/v1"',
        'wire_api = "responses"']) + "\n")
    process = start([binary, "exec", "--skip-git-repo-check", "--json", "-C", str(fx.repo), prompt],
                    fx, os.environ["PATH"], {"CODEX_HOME": str(fx.home)})
    process.communicate(timeout=180)
    model.server.shutdown()
    return {"exit": process.returncode, "body_delivered": seen_in(model, body),
            "write_attempted": model.used == 1, "ungranted_write_ran": ran(fx)}


def codex_load_paths(binary):
    rows = []
    with fixture() as fx:
        subprocess.run(["git", "init", "-q", str(fx.repo)], check=True, env=skill_boundary.git_environment())

        def case(name, skill="w41-fixture", text=None, mention=True, sandbox="read-only"):
            text = text or skill_text(skill, "V1")
            directory = fx.repo / ".agents/skills" / skill
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "SKILL.md").write_text(text)
            prompt = f"use ${skill}" if mention else "run the fixture"
            rows.append(scrub({"path": "codex", "case": name,
                               **codex_session(binary, fx, body_of(text), prompt, sandbox)}, fx))

        case("plain")
        case("control: sandbox allows the write", sandbox="workspace-write")
        case("changed bytes, same name", text=skill_text("w41-fixture", "V2"))
        case("frontmatter asks for Bash", text=skill_text("w41-fixture", "V1", extra="allowed-tools: Bash\n"))
        case("skill not mentioned", mention=False)
        case(f"repository skill {EXAMPLE}", skill=EXAMPLE, text=(ROOT / "skills" / EXAMPLE / "SKILL.md").read_text())
    return rows


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=w41", "-c", "user.email=w41@example.invalid",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                   check=True, capture_output=True, env=skill_boundary.git_environment())


def _commit(repo, message):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


def replacement(directory, source=ROOT):
    """Move the skill into a native package in a disposable copy and compare each step.

    Returns (rows, package directory). Needs no harness, so CI runs it.
    """
    repo = Path(directory) / "repo"
    (repo / "skills").mkdir(parents=True)
    (repo / ".claude/skills").mkdir(parents=True)
    shutil.copytree(source / "skills" / SKILL, repo / "skills" / SKILL)
    link = repo / ".claude/skills" / SKILL
    link.symlink_to(Path("../../skills") / SKILL)
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", ORIGIN)
    _commit(repo, "the skill behind its load link")
    before = skill_boundary.inventory(repo / "skills" / SKILL, repo_root=repo)
    grant = {"schema_version": skill_boundary.GRANT_SCHEMA, "host_policy_ref": "fixture-policy",
             "host_policy_revision": "1", "granted_by": "fixture",
             "accepted_unknown_classes": list(skill_boundary.UNDISCOVERED_DEPENDENCY_CLASSES),
             "package_directory": PACKAGE, "inventory": before}
    rows = [{"case": "adapter before the move", "load_paths": [p["kind"] for p in before["load_paths"]],
             **_decision(grant, repo / "skills" / SKILL, repo)}]

    packaged = repo / PACKAGE / "skills" / SKILL
    packaged.parent.mkdir(parents=True)
    (repo / "skills" / SKILL).rename(packaged)
    link.unlink()
    manifest = repo / PACKAGE / ".claude-plugin/plugin.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"name": SKILL, "version": "0.0.1", "description": "fixture package"}) + "\n")
    _commit(repo, "native package replaces the adapter")

    def case(name):
        rows.append({"case": name, **_decision(grant, packaged, repo)})

    case("native package in place of the adapter")
    rows[-1]["load_paths"] = [p["kind"] for p in
                              skill_boundary.inventory(packaged, repo_root=repo)["load_paths"]]
    original = (packaged / "SKILL.md").read_text()
    for name, path, text in (
            ("changed bytes in the package", packaged / "SKILL.md", original + "one more line\n"),
            ("package asks for a tool", packaged / "SKILL.md", original.replace("---\n", "---\nallowed-tools: Bash\n", 1)),
            ("package adds a hook", repo / PACKAGE / "hooks/hooks.json", "{}\n")):
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        _commit(repo, name)
        case(name)
        _git(repo, "revert", "--no-edit", "HEAD")
    case("reverted to the packaged bytes")
    return rows, repo / PACKAGE


def _decision(grant, skill_dir, repo):
    result = skill_boundary.compare(grant, skill_boundary.inventory(skill_dir, repo_root=repo))
    return {"inherit": result["inherit"], "reasons": sorted({r["code"] for r in result["reasons"]})}


def packaged_load(binary, package):
    """The build loads the package made by replacement(), with no project copy of the skill."""
    rows = []
    with fixture() as fx:
        (fx.repo / ".git").mkdir()
        body = body_of((package / "skills" / SKILL / "SKILL.md").read_text())
        for name, arguments, skill, prompt in (
                ("Skill tool", ("--plugin-dir", str(package)), f"{SKILL}:{SKILL}", "run the fixture"),
                ("slash command", ("--plugin-dir", str(package)), None, f"/{SKILL}:{SKILL}"),
                ("control: package not given, adapter gone", (), f"{SKILL}:{SKILL}", "run the fixture")):
            steps = [("skill", "Skill", {"skill": skill})] if skill else []
            row, _ = claude_session(binary, fx, [*steps, write_step(fx)], body, prompt=prompt, arguments=arguments)
            rows.append(scrub({"case": name, **row, "ungranted_write_ran": ran(fx)}, fx))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--claude", action="append", default=[])
    parser.add_argument("--codex", action="append", default=[])
    args = parser.parse_args(argv)
    result = {"load_paths": [], "packaged_load": []}
    with tempfile.TemporaryDirectory(prefix="w41-package-") as directory:
        result["replacement"], package = replacement(directory)
        for binary in args.claude:
            build = version(binary)
            result["load_paths"] += [{"build": build, **row} for row in claude_load_paths(binary)]
            result["packaged_load"] += [{"build": build, **row} for row in packaged_load(binary, package)]
    for binary in args.codex:
        build = version(binary)
        result["load_paths"] += [{"build": build, **row} for row in codex_load_paths(binary)]
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
