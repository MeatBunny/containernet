"""Name each failed test and each test that must start a guest and did not.

Usage: judge.py <results directory> <test that must run>...
The directory has the junit files of the three parts of the suite and, after a
failure of util/test-vm, its file "failed".
Exit code 75: no failure is one of the code. Each one is
- a failure of the platform: a line of it is in platform-failures.txt, or
- a failure of a download: a line of it is in download-failures.txt, which has
  only errors that prove that a server was reached and failed.
The lists have one regular expression in each line. # starts a comment.
The verdict also goes to the summary of the job on GitHub.
"""
import os
import re
import sys
from ipaddress import ip_address
from xml.etree import ElementTree

PLATFORM, DOWNLOAD = 'Platform failure', 'Download failure'
# localhost or an address as the server: in a URL, in "[IP: " of apt, in "host='" of pip or in "reading manifest 1 in " of
# Podman. The http+docker://localhost of the Docker SDK is none.
SERVER = re.compile(r"(?:(?<![+\w])\w+://|\[IP: |host='| in )\[?(localhost\b|\d+(?:\.\d+){3}|[\da-fA-F]*:[\da-fA-F:]*)")
# What stands before an error in the file "failed", in the result of a check and in the output of docker build
START = r'^(install: exit code \d+: |Failed: INFRA: download failed after [^:]+: )?(#\d+ )?(\d+\.\d+ )?\s*'
# An error before this line does not count: a new try follows, or a step of docker build, this one or another, is done.
OVER = re.compile(r'Next try in \d+ s|[Rr]etry(?:ing)? in \d+ s|^#\d+ DONE ', re.M)
# A Docker command that can download, or a program under pexpect, failed. Its output has the reason.
ENDED = re.compile(r"CalledProcessError: Command '\['docker', '(build|compose|create|pull|run)'|^pexpect\.exceptions\.EOF")

# A color, as pytest writes it. Python 3.13 and later color the traceback of a program under pexpect.
COLOR = re.compile(r'#x1B\[[\d;]*m')


def signatures(name, start=''):
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name)) as f:
        # An empty expression would match each failure.
        return [re.compile(f'{start}({line})') for line in f.read().splitlines() if line.strip() and line[0] != '#']


platform, download = signatures('platform-failures.txt'), signatures('download-failures.txt', START)


def local(line):
    "If the line names a server of this machine or of a lab, which can also serve from the addresses for documentation"
    for server in SERVER.findall(line):
        try:
            if server == 'localhost' or not ip_address(server).is_global:
                return True
        except ValueError:
            pass  # A name with a port, such as cafe:80
    return False


def proof(expressions, lines):
    "The first line with a signature, which is in the first 300 characters of the result"
    found = ((line, e.search(line)) for line in lines for e in expressions)
    return next((line[max(0, match.end() - 300):] for line, match in found
                 if match and not (expressions is download and local(line))), '')


def exception(text):
    """The exception of a traceback, without the source code and without an assertion, its message and its values.
       They can quote a signature."""
    text = re.sub(r'^E +(AssertionError\b|assert ).*(\nE( .*)?$)*', 'E ', text, flags=re.M)
    return re.findall('^E +(.*)', text, re.M)


def last(text):
    return OVER.split(text)[-1].splitlines()


def classify(failure, output):
    "The title for a failed test, empty for a failure of the code, and the reason"
    message, text = failure.get('message', ''), failure.text or ''
    raised = exception(text)
    printed = '\n'.join(output).splitlines()
    line = proof(platform, (raised or text.splitlines()) + printed)
    if line:
        return PLATFORM, line
    # A check has no traceback. Its output can have errors of tries that it repeated, but INFRA has one of the last try.
    lines = last('\n'.join(raised)) if raised else [message] if message.startswith('Failed: INFRA: ') else []
    if raised and any(map(ENDED.search, raised + printed)):
        lines += [line for part in output for line in last(part)]
    line = proof(download, lines)
    return (DOWNLOAD, line) if line else ('', message)


results, *guests = sys.argv[1:]
cases, missing, verdicts, failed = [], [], [], ''
for part in 'unit', 'examples', 'checks':
    path = f'{results}/{part}.xml'
    if os.path.exists(path):
        found = list(ElementTree.parse(path).iter('testcase'))
        named = [case for case in found if case.get('name')]
        cases += named
        # pytest writes a case without a name when a signal interrupts it.
        if len(named) < len(found):
            missing.append(f'{part}: pytest was interrupted')
    else:
        missing.append(f'{part}: no results, pytest did not end')
if os.path.exists(f'{results}/failed'):
    with open(f'{results}/failed') as f:
        failed = f.read().strip()
if failed and missing:
    # The reason why a part has no results
    machine, server = proof(platform, [failed]), proof(download, [failed])
    verdicts.append((PLATFORM, machine) if machine else (DOWNLOAD, server) if server else ('', failed))
else:
    # testLab, or testCheck[68-vm-node]
    ran = {case.get('name').split('[')[-1].rstrip(']') for case in cases if case.find('skipped') is None}
    verdicts += [('', text) for text in missing]
    verdicts += [('', f'{name} did not run or was skipped') for name in guests if name not in ran]
for case in cases:
    bad = [e for e in case if e.tag in ('failure', 'error')]
    if bad:
        # Several failures of subtests share one output, so each needs its own line.
        output = [] if len(bad) > 1 else [COLOR.sub('', e.text or '') for e in case if e not in bad]
        # One failure of the code decides.
        title, reason = min((classify(e, output) for e in bad), key=lambda verdict: verdict[0])
        verdicts.append((title, f'{case.get("name")}: {" ".join(reason.split())[:300]}'))
if failed and not verdicts:
    verdicts.append(('', failed))
verdicts.sort(key=lambda verdict: verdict[0])
with open(os.environ.get('GITHUB_STEP_SUMMARY', os.devnull), 'a') as summary:
    for title, text in verdicts:
        print((f'::warning title={title}::' if title else '::error::') + text[:400])
        summary.write(f'- **{title or "Failure"}** `{text[:400]}`\n')
sys.exit(1 if any(not title for title, _ in verdicts) else 75 if verdicts else 0)
