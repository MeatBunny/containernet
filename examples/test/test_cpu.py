"""Test all five CPU limits in cpu.py."""

import re
import subprocess
import sys

import pytest

from mininet.util import numCores


@pytest.mark.slow
def testCPU():
    "Received bandwidth decreases as the two hosts get less CPU time."
    out = subprocess.check_output( [ sys.executable, '-m', 'mininet.examples.cpu' ],
                                   stderr=subprocess.STDOUT, text=True, timeout=300 )
    rows = re.findall( r'^cfs\t([\d.]+)%\t(\S+)$', out, re.MULTILINE )
    assert [ pct for pct, _ in rows ] == [
        '%.1f' % ( cpus / numCores() * 100 ) for cpus in ( 1., .8, .6, .4, .2 ) ]
    rates = [ float( rate ) for _, rate in rows ]
    assert all( earlier > later > 0 for earlier, later in zip( rates, rates[ 1: ] ) )
