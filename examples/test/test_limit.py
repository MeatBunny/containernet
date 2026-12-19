"""Tests of the CPU limit examples."""

import re
import subprocess
import sys

import pytest

from mininet.net import Mininet


@pytest.mark.slow
def testLimit():
    "Check all five samples for both hosts against the CPU limit."
    code = """
from mininet.examples.limit import limit
from mininet.log import setLogLevel
setLogLevel( 'info' )
limit( bw=8, cpu=.1 )
"""
    out = subprocess.check_output( [ sys.executable, '-c', code ],
                                   stderr=subprocess.STDOUT, text=True, timeout=90 )
    assert 'Testing network 8.00 Mbps' in out
    results = re.findall( r'\*\*\* Results: \[([\d., ]+)\]', out )
    assert len( results ) == 1
    samples = [ float( v ) for v in results[ 0 ].split( ',' ) ]
    assert len( samples ) == 10
    assert all( 8 < sample < 12 for sample in samples ), samples


@pytest.mark.parametrize( 'example', [ 'cpu', 'limit' ] )
def testFailedDelegation( example ):
    "Both examples report failure without cleaning up another unnamed lab."
    code = """
import runpy
from unittest.mock import patch
with patch( 'mininet.cgroup._delegate', side_effect=RuntimeError( 'no delegation' ) ):
    runpy.run_module( 'mininet.examples.%s', run_name='__main__' )
""" % example
    net = Mininet( controller=None, lab='' )
    try:
        other = net.addHost( 'other' )
        result = subprocess.run( [ sys.executable, '-c', code ], capture_output=True,
                                 text=True, timeout=30 )
        assert other.shell.poll() is None
        assert result.returncode != 0 and 'no delegation' in result.stderr
    finally:
        net.stop()
