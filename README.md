# Migrate Projects Safely

A Codex skill for moving local Git projects into a workspace while preserving the repository and its local files. It inventories project roots, checks for destination collisions, and verifies the migrated paths. It also covers updating Codex trust entries and checking Codex Desktop project registration.

## Install

Clone this repository into the [Codex user skills directory](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills).

```bash
mkdir -p "$HOME/.agents/skills"
git clone https://github.com/xiyaofeng/migrate-projects-safely.git \
  "$HOME/.agents/skills/migrate-projects-safely"
```

Invoke `$migrate-projects-safely` in Codex and provide the source directories and destination workspace. Review the inventory and planned moves before execution. See [SKILL.md](SKILL.md) for the full workflow and command examples.

The helper requires Python 3.10 or newer and uses only the standard library.
