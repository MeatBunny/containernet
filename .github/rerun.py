"""Rerun the failed jobs of a workflow run when the platform or a download failed in each of them.

Usage: rerun.py <run ID>
A step ends with exit code 75 only after such a failure. GitHub gives the exit
code of a step only as an annotation of its job. The titles of the other
annotations name the kind of the failure.
"""
import json
import os
import subprocess
import sys

run = f'actions/runs/{sys.argv[1]}'


def api(path, *options):
    command = ['gh', 'api', f'repos/{os.environ["GITHUB_REPOSITORY"]}/{path}', *options]
    return json.loads(subprocess.run(command, check=True, stdout=subprocess.PIPE).stdout or '{}')


failed = [job for job in api(f'{run}/jobs?per_page=100')['jobs']
          if job['conclusion'] not in ('success', 'skipped')]
notes = {job['id']: api(f'check-runs/{job["id"]}/annotations?per_page=100') for job in failed}
ours = [job for job in failed
        if 'Process completed with exit code 75.' not in [note['message'] for note in notes[job['id']]]]
for job in failed:
    titles = [note['title'] for note in notes[job['id']]]
    # Not the name or another title, which a pull request can set to a workflow command
    kinds = [kind for kind in ('Platform failure', 'Download failure') if kind in titles]
    print(job['html_url'], 'not a failure of the platform or of a download' if job in ours else ' and '.join(kinds))
if failed and not ours:
    api(f'{run}/rerun-failed-jobs', '--method', 'POST')
    print('The failed jobs run again.')
