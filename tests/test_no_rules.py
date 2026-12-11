"""The public package holds the relay only: no rule, no engine, nothing from Agent Cop's side."""
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "cop"


def test_the_package_holds_no_rule_and_no_engine():
    files = sorted(p.name for p in PKG.iterdir() if p.is_file())
    assert files == ["__init__.py", "__main__.py", "cli.py", "console.html", "favicon.svg", "relay.py", "service.py"]
    code = "\n".join(p.read_text(encoding="utf-8") for p in PKG.glob("*.py"))
    assert "re.compile" not in code and "REGISTRY" not in code             # no pattern, no rule table
    imports = {l.split()[1].split(".")[0] for l in code.splitlines() if l.startswith(("import ", "from "))}
    assert imports <= {"__future__", "argparse", "asyncio", "getpass", "threading", "webbrowser", "json", "os", "time", "uuid", "sys", "secrets", "hashlib", "shutil", "subprocess", "urllib",
                       "pathlib", "httpx", "fastapi", "uvicorn", ""}, imports
