# Containernet

Rules for anybody who works on this project with an AI assistant.

## The project

Containernet is Mininet with Docker containers as hosts, plus VMs and Compose networks in a lab. This branch is the 4.x beta line. The Python package is `mininet`.

- `mininet/`: the package. `mininet/test/`: its unit tests.
- `examples/`: the examples, `examples/test/`: their tests.
- `checks/`: the checks, one shell script for each user action (`checks/README.md`).
- `ansible/install.yml`: the install. `doc/`: the guides. `util/`: helper scripts.

Supported systems: Ubuntu 24.04 and 26.04, Debian 13, Kali Linux and Rocky Linux 10. Rocky Linux 10 is supported with Podman only, not with Docker, and with SELinux in the mode enforcing. Debian-based distributions that are not named here can work, and they are not tested.

The one install path is the Ansible playbook of `README-beta.md`, then `pip install` into a venv. Do not add another install method.

## Safety and tests

The tests need root, and they change the network, the firewall and the Docker state of the machine. Never install or run the project, its tests or `mn` on a development machine. Run them only in a throwaway machine: a fresh VM that you delete after the tests, or a GitHub-hosted runner of GitHub Actions.

- The whole suite is one command: `make testall`. Run it as a normal user with `sudo` rights, in the venv of the install. It refuses to run on a machine that is neither a VM nor a GitHub-hosted runner. The override in `README-beta.md`, "Tests", is only for another throwaway machine, never for a development machine.
- A part of the suite for a change: `make testall SUITE=checks PYTEST_ARGS='-k 16-nat-rules'`. `checks/README.md` has the details.
- GitHub runs the tests when you push a test branch to your own fork. The name of the branch selects them:
  - `test/<name>`: the quick tests, on Ubuntu 24.04 and 26.04 without the slow tests.
  - `test/vm/<name>`: the whole suite in VMs, on each supported system.
  - `test/full/<name>`: everything, which is both of these and the whole suite with a host installation on GitHub's Ubuntu machines: Containernet is installed on the operating system of the machine itself, not in a VM on it.
- Once in a new fork, enable the workflows in its Actions tab. "Full tests: host installs" and "Full tests: VMs" have a schedule, and GitHub disables such workflows in a fork: enable each of them there too. They then also run each night.
- A push of a `test/...` branch to your fork needs no test before it, because this push starts the tests. `checks/README.md`, "Failed jobs on GitHub", explains a failed job.
- Before a change goes to `4.x-beta` or into a pull request, the whole suite passes on each supported system: with `make testall` in a throwaway VM of each system, or with a `test/full/<name>` branch on which each job passes. The quick tests alone are not enough. Reuse a passing run when the entire diff since that run consists of documentation edits that leave behavior unchanged. Check affected links, file references, formatting and examples directly. Changes to tested commands, fixtures or documentation that drives a build, install or test still need the full suite.
- A change of `ansible/`, `Makefile`, `Dockerfile`, `pyproject.toml` or `mnexec.c` needs a fresh install on each supported system before the tests. Each test job on GitHub starts with one.
- A repair gets a test that fails before the repair and passes after it.
- Never make a test pass by weakening it.

## Commits

- One logical change for each commit. No development debris.
- Subject in the imperative, about 60 characters.
- The body says what was broken or missing, why, and what the change does. It is as long as the change needs. No test history.

## Private data

Tracked files and commit messages hold no private data: no host names, domain names, IP addresses or networks of a private site, no user names, key paths, account ids or names of persons. The only host name is the one of the project URL. Local notes stay out of git, and tracked files do not link to them.

The setup of your AI assistant or editor is private data too: its settings, personal rules, keys and tokens. `.gitignore` keeps these files out. Never add one with `git add -f`. The only shared rule files are `AGENTS.md` and `CLAUDE.md`. A rule for all assistants goes into `AGENTS.md`.
