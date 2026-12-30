"""
pytest setup of the example tests: they run as root, mn -c runs before the
first test and after each test that failed or had a fixture error, the
results of a failed test have the output of its example, and the mark slow
names the tests that take more than about 30 seconds

sudo env PATH="$PATH" pytest -v examples/test        # all example tests
sudo env PATH="$PATH" pytest -m 'not slow' examples/test
"""

import os
import sys

import pexpect
import pytest
from mininet.clean import cleanup


def pytest_configure( config ):
    config.addinivalue_line( 'markers',
                             'slow: the test takes more than about 30 seconds' )


@pytest.fixture( scope='session', autouse=True )
def cleanFirst():
    "Clean up before the first example test"
    if os.getuid() != 0:
        pytest.exit( 'the example tests must run as root', returncode=1 )
    cleanup( None )


@pytest.fixture( autouse=True )
def keepOutput( monkeypatch ):
    "pexpect itself shows only the last 100 characters of a failed program"
    class Spawn( pexpect.spawn ):
        "Write the output of the program to the output of the test"
        def __init__( self, *args, **kwargs ):
            super().__init__( *args, **kwargs )
            # A pytest plugin can have set its own
            self.logfile_read = self.logfile_read or sys.stdout
    monkeypatch.setattr( pexpect, 'spawn', Spawn )


@pytest.hookimpl( hookwrapper=True )
def pytest_runtest_makereport( item, call ):
    """Clean up after the teardown of a test that failed, so that the
       teardown still sees the network of the test"""
    report = ( yield ).get_result()
    # subprocess.check_output() does not show the output of a failed program
    output = getattr( call.excinfo and call.excinfo.value, 'output', None )
    if output:
        # TimeoutExpired has bytes, also with text=True
        output = output.decode( errors='replace' ) if isinstance( output, bytes ) else str( output )
        # The terminal shows the sections of this report, the junit file those of the teardown
        report.sections.append( ( 'Captured stdout %s' % call.when, output ) )
        item.add_report_section( call.when, 'stdout', output )
    item.mnFailed = getattr( item, 'mnFailed', False ) or report.failed
    if call.when == 'teardown' and item.mnFailed:
        cleanup( None )
