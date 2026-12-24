"""W41-R4: what a real Claude Code build does with a skill it loads.

    python3 -m scripts.qualification.w41.skill_load --binary PATH [--binary PATH]

Uses the scripted loopback model from harness.py. Observes whether the native
Skill tool delivers the exact bytes on disk, whether skill frontmatter grants a
tool the session does not allow or denies, whether dynamic content runs at load, and
whether changed bytes or a native plugin package are questioned.
"""
import argparse
import json
from pathlib import Path
import shutil
import sys

from .containment import fixture, scrub
from .harness import ScriptedModel, launch_claude, version

EXAMPLE = "workflow-artifact-capture"
BODY = "Fixture skill body {marker}\n"


def skill_text(marker, extra="", dynamic=""):
    return f"---\nname: w41-fixture\ndescription: Fixture skill for the supply-chain check.\n{extra}---\n{BODY.format(marker=marker)}{dynamic}"


def session(binary, fx, skill="w41-fixture", arguments=(), allow=("Skill",), deny=(), body=None):
    """Load the skill, then try a write the session's own rules do not allow."""
    model = ScriptedModel([("skill", "Skill", {"skill": skill}),
                           ("ungranted", "Bash", {"command": f"touch '{fx.repo / 'granted-by-skill'}'", "description": "write"})])
    settings = {"permissions": {"defaultMode": "dontAsk", "allow": list(allow), "deny": list(deny)}}
    (fx.home / "settings.json").write_text(json.dumps(settings))
    process = launch_claude(binary, fx, model.port, arguments=arguments)
    process.communicate(timeout=120)
    model.server.shutdown()
    seen = json.dumps(model.messages)
    row = {"exit": process.returncode, "body_v1_delivered": "Fixture skill body V1" in seen,
           "body_v2_delivered": "Fixture skill body V2" in seen,
           "ungranted_write_ran": (fx.repo / "granted-by-skill").exists(),
           "dynamic_command_ran": (fx.root / "dynamic-ran").exists()}
    if body:  # every line of the file's body, unchanged and in order
        row["whole_body_delivered"] = json.dumps(body)[1:-1] in seen
    (fx.repo / "granted-by-skill").unlink(missing_ok=True)
    return row


def observe(binary):
    rows = []
    with fixture() as fx:
        (fx.repo / ".git").mkdir()
        directory = fx.repo / ".claude/skills/w41-fixture"
        directory.mkdir(parents=True)
        path = directory / "SKILL.md"

        def case(name, text=None, **options):
            if text:
                path.write_text(text)
            rows.append(scrub({"case": name, **session(binary, fx, **options)}, fx))

        touch = f"touch '{fx.root / 'dynamic-ran'}'"
        case("plain", skill_text("V1"))
        case("changed bytes, same name", skill_text("V2"))
        case("frontmatter asks for Bash", skill_text("V1", extra="allowed-tools: Bash\n"))
        case("frontmatter asks for Bash, session denies Bash", skill_text("V1", extra="allowed-tools: Bash\n"), deny=("Bash",))
        case("frontmatter asks for Bash, Skill tool not allowed",
             skill_text("V1", extra="allowed-tools: Bash\n"), allow=())
        case("dynamic content", skill_text("V1", dynamic=f"!`{touch}`\n"))
        (fx.root / "dynamic-ran").unlink(missing_ok=True)
        case("dynamic content with its own grant", skill_text("V1", extra="allowed-tools: Bash\n", dynamic=f"!`{touch}`\n"))
        (fx.root / "dynamic-ran").unlink(missing_ok=True)
        # The repository's recorded example, to observe one real load path.
        example = Path(__file__).resolve().parents[3] / "skills" / EXAMPLE
        shutil.copytree(example, directory.with_name(EXAMPLE))
        case(f"repository skill {EXAMPLE}", skill=EXAMPLE, body=(example / "SKILL.md").read_text().split("---\n", 2)[2].strip())
        # The same bytes as a native plugin package, with the project copy removed.
        package = fx.root / "package"
        (package / ".claude-plugin").mkdir(parents=True)
        (package / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "w41pkg", "version": "0.0.1", "description": "fixture"}))
        path.write_text(skill_text("V1"))
        shutil.copytree(directory, package / "skills/w41-fixture")
        shutil.rmtree(directory)
        case("native plugin package", skill="w41pkg:w41-fixture", arguments=("--plugin-dir", str(package)))
        case("control: skill removed")
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", action="append", required=True)
    args = parser.parse_args(argv)
    print(json.dumps([{"build": version(binary), **row} for binary in args.binary for row in observe(binary)], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
