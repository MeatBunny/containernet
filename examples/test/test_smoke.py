#!/usr/bin/env python3

"""
Smoke test for the Containernet examples without a test of their own:
each example starts, answers at its CLI, and stops with exit status 0.
Nothing follows the stop message on its line, and each container has
an interface.
"""

import io
import os
import re
import shutil
import subprocess
import sys

import pytest
import pexpect
from mininet.util import quietRun

PROMPT = 'containernet>'
PINGALL = [ ( 'pingall', r'Results: 0% dropped' ) ]
EXAMPLES = [
    ( 'python -m mininet.examples.containernet_example', PINGALL ),
    ( 'python -m mininet.examples.containernet_example_ipc', PINGALL ),
    ( 'env CONTAINERNET_LAB=ab python -m '
      'mininet.examples.containernet_example_ipc', PINGALL ),
    ( 'python -m mininet.examples.containernet_volume_example', PINGALL ),
    ( 'python -m mininet.examples.containernet_topology_example', PINGALL ),
    # The CMD of the httpd image must run httpd, and httpd must answer d1
    # over the network. The image has no ip, but d2 gets its address.
    ( 'python -m mininet.examples.containernet_example_cmd_field',
      [ ( 'sh docker top mn.d2', 'httpd' ),
        ( 'd1 curl -s -m 10 http://10.0.0.252/', 'It works!' ) ] ),
    ( 'python -m mininet.examples.dockerhosts', [] ),
]


@pytest.mark.parametrize( 'cmd, dialogue', EXAMPLES,
                          ids=[ 'example', 'ipc', 'ipc_lab', 'volume',
                                'topology', 'cmd_field', 'dockerhosts' ] )
def testSmoke( cmd, dialogue ):
    # The volume example mounts /home/user/vol1 of the host
    hadHomeUser = os.path.exists( '/home/user' )
    out = io.StringIO()
    try:
        p = pexpect.spawn( cmd, timeout=300, encoding='utf-8' )
        p.logfile_read = out
        p.expect( PROMPT )
        for line, answer in dialogue:
            p.sendline( line )
            p.expect( answer )
            p.expect( PROMPT )
        p.sendline( 'exit' )
        p.expect( pexpect.EOF )
        p.close()
        assert p.exitstatus == 0
        assert not re.findall( r'.*Stopping network\S.*', out.getvalue() )
        assert 'has no interfaces' not in out.getvalue()
    finally:
        print( out.getvalue() )
        if not hadHomeUser:
            shutil.rmtree( '/home/user', ignore_errors=True )


def testComposeLabWithoutProject():
    "lab.py without its Compose project ends with an error and leaves nothing"
    lab = os.path.join( os.path.dirname( os.path.abspath( __file__ ) ), '..',
                        'compose_network', 'lab.py' )
    p = subprocess.run( [ sys.executable, lab ], stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, timeout=120 )
    assert p.returncode == 1 and 'addExternal: no device' in p.stdout
    assert 'mn.d1' not in quietRun( 'docker ps -a --format {{.Names}}' ).split()
    assert not os.path.exists( '/sys/class/net/s1-eth1' )
