# Migrate Projects Safely

A Codex skill for inventorying, moving, and verifying local Git projects while preserving history and local files. It supports exclusive same-volume moves on macOS and Linux, and verified cross-volume copies on supported macOS volumes. Cross-volume migration retains the original for manual rollback and cleanup. It also covers transferring explicit Codex trust settings and checking Codex Desktop project registration.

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

The workflow uses the skill’s `.venv/bin/python` when available. Its fallback checks that `python3` is at least 3.11. Both trust preview and execution with nonempty changes require the pinned wheel in the same interpreter. Invoke `$migrate-projects-safely` in Codex with the source directories and destination workspace. Review the exact move plan and verify the result before making any authorized trust edits. For an external-to-internal copy, use `plan --state-dir /Volumes/SourceVolume/private-migration-state` outside the repository, on the source volume (private mode 0700); unplugging that volume makes its records unavailable. See [SKILL.md](SKILL.md) for the workflow, recovery notes, and Python API.

## Regression tests

```bash
.venv/bin/python -B -m unittest discover -s tests -v
```
