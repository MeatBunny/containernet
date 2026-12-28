"""Name each failed test and each test that must start a guest and did not.

Usage: judge.py <results directory> <test that must run>...
The directory has the junit files of the three parts of the suite and, after a
failure of util/test-vm, its file "failed".
Exit code 75: each failure has a line that matches a regular expression of
platform-failures.txt, so the machine failed. A line of that list that starts
with # is a comment.
"""
import os
import re
import sys
from xml.etree import ElementTree

results, *guests = sys.argv[1:]
cases, missing, ours, platform = [], [], [], []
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
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'platform-failures.txt')) as f:
    # An empty expression would match each failure.
    signatures = [re.compile(line) for line in f.read().splitlines() if line.strip() and line[0] != '#']


def proof(lines):
    "The first line with a signature"
    return next((line for line in lines if any(s.search(line) for s in signatures)), '')


def reported(failure):
    """The exception of a traceback, without the source code and without an assertion, its message and its values.
       They can quote a signature. Without a traceback, the whole text."""
    text = failure.text or ''
    raised = re.sub(r'^E +(AssertionError\b|assert ).*(\nE( .*)?$)*', 'E ', text, flags=re.M)
    return re.findall('^E +(.*)', raised, re.M) or text.splitlines()


failed = ''
if os.path.exists(f'{results}/failed'):
    with open(f'{results}/failed') as f:
        failed = f.read().strip()
if failed and missing:
    # The reason why a part has no results
    (platform if proof([failed]) else ours).append(failed[:300])
else:
    # testLab, or testCheck[68-vm-node]
    ran = {case.get('name').split('[')[-1].rstrip(']') for case in cases if case.find('skipped') is None}
    ours += missing + [f'{name} did not run or was skipped' for name in guests if name not in ran]
for case in cases:
    bad = [e for e in case if e.tag in ('failure', 'error')]
    if not bad:
        continue
    # Several failures of subtests share one output, so each needs its own line.
    output = [] if len(bad) > 1 else [line for e in case if e not in bad for line in (e.text or '').splitlines()]
    lines = [proof(reported(e) + output) for e in bad]
    reason = lines[0] if all(lines) else bad[lines.index('')].get('message', '')
    (platform if all(lines) else ours).append(f'{case.get("name")}: {" ".join(reason.split())[:300]}')
if failed and not ours + platform:
    ours.append(failed[:300])
for text in ours:
    print('::error::' + text)
for text in platform:
    print('::warning title=Platform failure::' + text)
sys.exit(1 if ours else 75 if platform else 0)
