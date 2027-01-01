# Checks

A check is a shell script that tests one code path through a user action. pytest runs each check as one test. `make test` does not run the checks. `make testall` runs the unit tests, the example tests and the checks.

## Run the checks

Install Containernet as `README-beta.md` in the project root shows. Then run the checks as a normal user who can use `sudo` without a password:

```
cd containernet
source venv/bin/activate
pytest checks
```

Some options:

```
pytest checks -k 16-nat-rules          # one check
pytest checks -m 'not slow'            # without the slow checks
pytest checks -rA                      # the output of each check in the report
```

The checks change the system. They install helper packages, pull Docker images and start networks. Run them only in a fresh throwaway VM or on a GitHub-hosted runner.

## Run the whole suite in a test VM

`util/test-vm` starts such a VM as a [VM node](../doc/vm-integration.md#native-vm-nodes), installs Containernet in it as `README-beta.md` shows, runs `make testall` with the slow tests and deletes the VM. It tests the commit that is checked out, without your open changes. From the project directory:

```
sudo apt-get install dnsmasq-base 7zip
sudo venv/bin/python3 util/test-vm debian13-server /tmp/results
```

| System | The image, from its publisher |
|---|---|
| `ubuntu24.04-server` | The cloud image of Ubuntu 24.04 Server |
| `ubuntu26.04-server` | The cloud image of Ubuntu 26.04 Server |
| `debian13-server` | The cloud image of Debian 13 |
| `rocky10-server` | The cloud image of [Rocky Linux 10](../doc/podman.md#rocky-linux-10), with Podman, SELinux in the mode enforcing and firewalld |
| `ubuntu24.04-desktop`, `ubuntu26.04-desktop` | The newest desktop ISO of the release, installed with the default settings of its installer |
| `kali-desktop` | The prebuilt QEMU image of Kali Linux, with its default desktop. The archive has about 4 GB and needs `7zip` |

The clone is in the home directory of a normal user. With the option `--opt`, as in `util/test-vm --opt debian13-server /tmp/results`, it is in `/opt/containernet` and root owns it. Then root installs Containernet and runs the unit tests and the example tests in a login shell. The checks still run as the user.

With `--registry-mirror URL`, for example `--registry-mirror https://mirror.gcr.io`, Docker or Podman in the VM pulls the images of Docker Hub from this mirror first, and from Docker Hub when the mirror fails. `sudo python3 util/registry-mirror URL` sets the same on any machine. A mirror that is already in `daemon.json`, or that an earlier call set, stays after the new one. The checks get the URL as `REGISTRY_MIRROR`, and check 70 fails when the engine does not use it.

The machine needs an installed Containernet, KVM with nested virtualization, 4 CPUs, 10 GB of free memory, 40 GB of free disk space and a route to the Internet. A run takes a few hours. On GitHub, `.github/workflows/vm.yml` runs the command each night for each system, with and without `--opt` (the desktops only without it). When no failure of a run is one of the code, the failed jobs run again once, see [Failed jobs on GitHub](#failed-jobs-on-github).

The tool downloads the newest image or ISO and compares it with the checksum file of the publisher. For an Ubuntu desktop, it runs the installer in a VM first and keeps the installed system in `/var/lib/containernet/images/<system>.qcow2`. The next runs start from this file, without a download. Delete the file to install a newer release.

The tool starts a small lab on the machine: one switch, the VM, a NAT node and `dnsmasq` for DHCP and DNS on that switch. At the end, it stops the lab and removes it.

Each stage starts with a line `=== <time> <stage>`:

| Stage | What happens |
|---|---|
| `download` | The image and its checksum |
| `kvm` | `/dev/kvm` opens on the machine, and after the boot in the VM |
| `network` | The lab starts, and after the boot the VM reaches PyPI. On an Ubuntu desktop, NetworkManager must manage the network interface |
| `image` | Only for an Ubuntu desktop without a stored image: the installer runs, and the tool compresses the disk |
| `boot` | The VM boots and its guest agent answers |
| `install` | The steps of `README-beta.md` in the VM |
| `tests` | The unit tests, the example tests and the checks |

The first failure ends the run with exit code 1 and the last line `FAILED <stage>: <reason>`. A failed part of the suite does not stop the next part. The results directory must be new. It gets:

| File | Contents |
| --- | --- |
| `failed` | After a failure, the stage and the reason |
| `log`, `status` | The output of the steps in the VM, and the exit code and the seconds of each step |
| `unit.xml`, `examples.xml`, `checks.xml` | The junit files: the start of each part, and the time and the output of each test |
| `checks/NN-name.ts` | The output of a check, with the time in seconds since 1970 before each line. A check that hangs has its last line here |
| `prep-memory.console`, `vm1-memory.console`, `vm2-memory.console`, `vm3-memory.console` | After a boot timeout of this guest of check 68, its whole kernel log, from its memory. The first three also come after a command in a guest or a call to its hypervisor got no answer in time. At the end, it has the stack, but not for `prep`, which boots the image as it comes |
| `prep-*.png`, `vm1-*.png` | The screen of a guest of check 68 on QEMU at such a timeout |
| `load.txt`, `machine-load.txt` | The load of the VM and of the machine below it, one line each 15 seconds, see `util/load.sh`. In `machine-load.txt`, `QEMU` is the memory of the test VM and how much of it is in pages of 2 MiB |
| `kernel.txt`, `machine-kernel.txt` | The kernel log of the VM and of the machine |
| `journal.txt` | The whole journal of the VM |
| `system.txt`, `machine.txt` | The system, the CPU, the options of KVM, the memory and its huge pages, the disk, the clock and the network of the VM and of the machine. `machine.txt` also has the packages |
| `packages.txt` | The versions of the packages in the VM, also those of Python |
| `registry.txt` | The mirror of Docker Hub that Docker or Podman in the VM uses, and whether the test user and root have a login to Docker Hub. `machine.txt` has the same for the machine. With Docker, a line `trying next host` in `journal.txt` names an image that the mirror did not give |
| `console.log`, `screen.png`, `hypervisor.log` | The serial port, the last picture of the screen and the output of QEMU |
| `dnsmasq.log` | The DHCP and the DNS requests of the VM |
| `installer.log` | The serial port while the installer of a desktop runs |

All times are in UTC. The tool copies the files out of the VM every 30 seconds, so they are there after a VM that hangs or a tool that something kills. After SIGTERM, the tool interrupts the tests, collects all files again and ends.

The jobs on GitHub without a VM have the same names for the same things: the junit files, `checks/`, `load.txt`, `kernel.txt`, `machine.txt`, `packages.txt` and `registry.txt`. Their `journal.txt` holds only the kernel, systemd, Docker, Open vSwitch and the network services.

With the option `--keep`, a failure does not end the lab. The tool collects the results, prints the line `FAILED` and leaves the lab and the VM running, so that you can test the failed item alone. After a pass, or when the VM did not boot, the tool ends as without the option.

[`mn --cmd`](../doc/automation.md#send-a-line) runs a command as root in the VM, also without a terminal. Run it on the machine, in the project directory. These commands run one check as the test user, copy a changed file into the VM and read the log:

```
sudo venv/bin/mn --timeout 3600 --cmd 'vm1 runuser -l tester -c "cd containernet && . venv/bin/activate && make testall SUITE=checks PYTEST_ARGS=-k16-nat-rules"'
sudo venv/bin/mn --cmd 'py vm1.copyTo( "checks/16-nat-rules.sh", "/tmp/new", overwrite=True )' && sudo venv/bin/mn --cmd 'vm1 cp /tmp/new /home/tester/containernet/checks/16-nat-rules.sh'
sudo venv/bin/mn --cmd 'vm1 tail -n 50 /home/tester/out/log'
```

`--timeout` is the time limit of the command in seconds, 60 without it. A test needs a finished install. After a change in `mininet/`, first run the first command with `pip install .` in place of `make testall ...`. With `--opt`, the clone is in `/opt/containernet`, and `vm1 bash -lc` takes the place of `vm1 runuser -l tester -c` for everything but the checks. `sudo venv/bin/mn --cmd exit` stops the lab and deletes the VM. SIGTERM to the tool does the same.

For CPU limits and cgroup placement, run `make testall SUITE=checks PYTEST_ARGS='-k "15-cfs-host-cgroup2 or 26-mnexec-cgroup"'` from the installed venv. Check 15 covers the host shell, `popen()`, `util/m`, quotas and pinning. Check 26 exercises `mnexec -g` directly. For new checks, read [the node's cgroup path](../README-beta.md#workload-cgroups-and-cpu-limits) from `node.cgroupPath` while the lab runs. Compare that path relative to `/sys/fs/cgroup` with the process's entry in `/proc/<pid>/cgroup`.

## How a check runs

`test_checks.py` runs each file `checks/NN-name.sh` with `bash`, in the order of the names. The test ID is the name without `.sh`.

- The current directory is the project directory.
- The check runs as the user of pytest, with the venv of pytest first on `PATH`.
- These variables are set: `D` (the project directory), `CHECKS` (this directory), `CHECK_DIR` (an empty work directory), `CHECK_LIMIT` (the seconds that one download gets: 30 less than the time limit of the check), `CHECK_END` (the end of all downloads, in seconds from the start of the check: 2370) and `OWNER`. When the user can write the project directory, `OWNER` is `user`. When root owns the project directory, for example a clone in `/opt`, it is `root`. Then `root` runs its command in a login shell of root.
- A check ends when it prints nothing for 600 seconds. Each new output starts this time limit again, so a check that prints while it works can take as long as a slow machine needs. `LONG` in `test_checks.py` gives a longer limit to the checks that are silent for longer. No check runs longer than 2400 seconds, also when pytest was killed. At a limit, the check gets TERM, and KILL if it still runs 30 seconds later. When pytest is interrupted, its check ends in the same way, with KILL after 5 seconds. The last line of the output, `TIMEOUT after <seconds>: ...`, names the limit that ended the check. It is `TIMEOUT by the check itself: exit code <n>` when the check ends with exit code 124 or 137 before a limit. After a time-out, `test_checks.py` will kill each process of the check that lives on, also behind `sudo`, and name it in the output.
- After the check, `test_checks.py` removes `CHECK_DIR`. The `*.png` and `*.console` files in it, the screen and the kernel log of a guest that did not boot, first go to the directory of the junit file of pytest (`--junitxml`), or to `/tmp` without one. The output begins with their paths. After a time-out, the output first gets the last 30 lines of each text file in `CHECK_DIR` that is not empty.

The exit code of the check gives the result:

| Exit code | Result |
|---|---|
| 0 | Pass. |
| 77 | Skip. The reason is the text of the last `SKIP:` line. The system cannot run the check, for example a kernel feature is missing. |
| 75 | Fail with the text `INFRA`. A download failed after its tries. This is not a fault of the product. On GitHub, a job needs [more proof](#failed-jobs-on-github) for that. |
| Other | Fail. The message shows the last 5 lines of the output. A time-out also fails. |

After a failure, `test_checks.py` runs `mn -c --all`, which removes each lab, also a lab with an id, so that the next check starts on a clean system.

The mark:

- `slow`: the checks 13, 49 and 53. Each takes more than 5 minutes.

## Add a check

1. Write `checks/NN-name.sh`. `NN` sets the order. The second line names what the check proves.
2. Start the check with `. "$CHECKS/lib.sh"`. `lib.sh` gives these variables and functions:
   - `ENGINE`: the container engine behind the `docker` command, `docker` or `podman`.
   - `DOCKER_SOURCE`: `docker_source` of the playbook. `distribution` when `docker.io` and the Docker Compose of the distribution are installed, else `docker`.
   - `DOCKER_REPO_MIRROR`: `docker_repo_mirror` of the playbook, the Docker apt repository or a mirror of it. The environment of the checks can set it, else it is the default of `ansible/install.yml`.
   - `PLAY`: the playbook command of `README-beta.md` as an array. With Podman, it has `-e containernet_engine=podman`, with Docker of the distribution `-e docker_source=distribution`, with `DOCKER_REPO_MIRROR` from the environment `-e docker_repo_mirror=$DOCKER_REPO_MIRROR`.
   - `root <command>`: the command as root with the venv first on `PATH`.
   - `pass`, `fail`, `skip` and `infra`: print the text and exit with the code of the result.
   - `need <text> <command...>`: run the command. When it fails, the check fails with the text.
   - `clean_mn`: run `mn -c --all`, which removes each lab, also a lab with an id. Use it in a trap.
   - `download <log> <command...>`: run a command that downloads, with its output in `<log>`. See "Download errors".
   - `show_cause <log>`: after a failed build, print the lines of the log that name the cause: the first 20 error lines of apt, Ansible, Docker and pip, then the last 10 lines. `CHECK_DIR` is removed after the check, so only the output keeps them.
   - `apt_helper <package...>`: install helper packages and say so. When they do not install, the check ends with `INFRA`.
   - `images_note` and `images_restore`: for a check that builds or pulls Docker images. Call `images_note` before the trap. Call `images_restore` in the trap. It removes the images that the check added and the build cache. Each image name from before the check stays, also after a new build of that image.
3. Use a user action and assert its result: a ping result, a file, a limit read back from the cgroup, an exit code and an output line. Print the values that you assert. In a long check, start each phase (a build, a pull, a run) with an output line `== <text>`. A test runner can time each phase, see `CHECK_TS` in `lib.sh`.
4. Write only to `$CHECK_DIR` or `/tmp`. The project directory can belong to root.
5. Clean up. If the check starts a network, use `trap clean_mn EXIT`. Remove the containers, images and files that the check made. For images, use `images_note` and `images_restore`. A check must not depend on another check.
6. Let a long check print while it works, one line for each step. If a step is silent for more than 600 seconds, or one download needs more than 570, add the check to `LONG` in `test_checks.py`. A program in a pipe can hold its output back: run Python with `-u`. If the check takes more than 5 minutes, add it to `SLOW`.

## Download errors

A failed download is not a fault of the product. `download-errors.txt` holds the patterns of a download error, one extended regular expression on each line. Examples are HTTP 403, 429 and 5xx, a failed name lookup, a refused connection, a time-out, the Docker Hub pull limit and the apt messages of a mirror that is out of step with itself: an index file of the wrong size or hash (a mirror in sync), the summary "Some index files failed to download" and a 404 for a pool file that the index of the mirror names. A wrong package name, a wrong suite and a repository without a valid signature give other apt messages, so they stay a fault of the product.

`download <log> <command...>` prints the command and runs it. If the command fails and its output has a download error, the function waits and tries again. It makes 3 tries in all. It prints one line for each try with the exit code, the time that it took and the error line, and below it the lines of `apt-get` with the size and the rate of its downloads (`Fetched ...`). After 3 tries with a download error, the check ends with `INFRA: download failed after 3 tries: <line>` and exit code 75. Before each new try, the function checks the time: if the wait and a try as long as the longest try so far do not fit in the time of the download, the check ends with `INFRA` and exit code 75 after fewer tries, not with a time-out.

All tries of one download together get `CHECK_LIMIT` seconds, and they end at `CHECK_END`. So a slow download does not take the time of the next one. The limit also ends a try of a `sudo` command that is still running. The function prints the last lines of the log. If the last line shows that apt was in a download, the check ends with `INFRA`. Else the function returns the exit code 124, or 137 after a KILL. The 30 seconds between `CHECK_LIMIT` and the time limit are for the report and the trap of the check.

No download starts in the last 150 seconds before `CHECK_END`. Then the check ends with `INFRA: a slow download left no time for the next step: <line>` when slow downloads of apt, each a minute or more with less than 1000 kB/s, used up the time that is missing. Else it fails. A check that needs more time to clean up lowers `CHECK_END` first, as check 40 does. A download in its trap must print too, because the limit for silence also ends a trap.

A failure without a download error gets no second try. A host name that does not exist (NXDOMAIN) is a fault of the product. It also gets no second try.

## Failed jobs on GitHub

The last step of a job, "Judge the results", runs `.github/judge.py`. It puts each failed test into one of three classes. The annotations and the summary of the job name the class and show the line that decided it.

| Class | What decides it |
|---|---|
| Platform failure | The exception or the output of the test has a line that `.github/platform-failures.txt` lists, for example an error of KVM. |
| Download failure | The test has a line that `.github/download-failures.txt` lists. Such a line proves that a server outside was reached and then failed: a status 429 or 5xx, a wrong size or hash of a fetched file, a file that was cut after a part of it came, or a slow download that used up the time (see below). The line is in the exception, or in the output after a failed `docker` command or a program that ended too early. For a check with the result `INFRA`, it is the first download error in the log of the last try. An error that a retry inside the command overcame can stand there. The cost is one rerun of a job, and its second failure stays red. |
| Failure of the code | Everything else, also a part of the suite without results and a test that must run and did not. |

"Nothing answered" is no such proof: an unknown host name, a refused connection, a time-out without data, a connection that ended without an answer or a certificate error is a failure of the code. A test VM downloads through the NAT and the DNS of a lab, and a test can change the firewall of the machine, so a fault of the code gives the same error. A line that names `localhost` or an address that is not a global one as the server, such as a private one or one for documentation, is no proof either, because a lab serves from such addresses.

An error does not count when a message such as `Next try in 10 s` or the end of any `docker build` step (`#6 DONE 46.4s`) follows it. When a test VM does not get as far as the tests, the same lists judge the reason in the file `failed`.

A download that is only slow is proven by what came. For a check, apt was still in a file after its first one at the time limit, or an earlier download with less than 1000 kB/s left no time for the next step. For the installer of a desktop, which gets 70 minutes and takes up to 24 with a fast network, `machine-load.txt` shows 45 minutes or more with 10 to 999 kB/s.

When a job has only failures of the first two classes, the step ends with exit code 75, else with 1. The job is red in both cases. When each failed job of a workflow run ended with 75, `.github/workflows/rerun.yml` runs these jobs again, once. A second failure stays. A failed download in an install step of the workflow itself is not judged, so it gets no new run.

## Native VM checks

On a fresh x86-64 test VM with nested KVM, run
`make testall SUITE=checks PYTEST_ARGS='-k "67-cloud-hypervisor-install or 68-vm-node"'`
as the normal user in the venv after the beta playbook install.
Check 67 verifies QEMU/KVM, OVMF and the pinned Cloud Hypervisor
assets, repeats the installation and
rejects invalid checksums. Check 68 downloads a pinned Debian cloud
image and guest-agent package, verifies their digests and prepares
the guest offline. Allow several GiB of free disk and RAM for two
1 GiB guests. It runs QEMU and Cloud Hypervisor together and checks
agent commands, binary file transfer, the QEMU VNC socket, disk isolation,
network traffic, shaping, hotplug, live IP changes, shutdown and recovery.
For each start of a guest, it prints the time, the uptime of the guest,
the CPU time that other VMs took from the machine and the time of one
access to an emulated device. The first start measures the machine: when
three times its time, but not more than 1000 seconds, is longer than the
usual boot limit of a later guest, that guest gets this limit.
If a guest on QEMU does not start in time,
it also prints the timer of each CPU of the guest.
A skip for missing
KVM provides no evidence of guest functionality. The Internet in a Box
tests that boot OpenWrt also skip without x86-64 and accessible KVM.
Before accepting a release, enable nested KVM and verify that check 68
and the OpenWrt tests run and pass. To run the example tests separately,
use `make testall SUITE=examples TESTS=examples/test/test_internetinabox.py`.

For [converted Linux microVMs](../doc/vm-integration.md#convert-a-docker-image-once),
install with the playbook option `-e microvm=true` on an x86-64 Docker CE
test VM with nested KVM. Run `make testall SUITE=checks PYTEST_ARGS='-k 69-microvm'`
in the venv. Check 69 converts the local example image, boots two guests
and verifies their traffic, hotplug, file transfers and independent overlays.
It skips a lab without the optional guest assets.
