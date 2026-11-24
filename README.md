# Migrate Projects Safely

A Codex skill for inventorying, moving, and verifying local Git projects on the same filesystem while preserving history and local files. It also covers transferring explicit Codex trust settings and checking Codex Desktop project registration.

## Install

Clone this repository into your Codex user skills directory.

```bash
mkdir -p "$HOME/.agents/skills"
git clone https://github.com/xiyaofeng/migrate-projects-safely.git \
  "$HOME/.agents/skills/migrate-projects-safely"
```

Use Python 3.11 or newer and Git on macOS or Linux. For Codex TOML edits, install the pinned dependency in the Python environment used to run the helper. From the skill directory, you can use an isolated virtual environment.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
```

Use `.venv/bin/python` in place of `python3` in the workflow when using this environment. Invoke `$migrate-projects-safely` in Codex with the source directories and destination workspace. Review the exact move plan and verify the result before making any authorized trust edits. See [SKILL.md](SKILL.md) for the workflow, recovery notes, and Python API.

## Regression tests

```bash
.venv/bin/python -B -m unittest discover -s tests -v
```
