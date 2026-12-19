"""CPU controls on delegated host groups."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from mininet.mn import HOSTS
from mininet.net import Mininet
from mininet.node import CPULimitedHost, Host
from mininet.nodelib import NAT
from mininet.util import custom, customClass, numCores
from mininet.vm import QEMU


@pytest.fixture
def net():
    network = Mininet( controller=None )
    try:
        yield network
    finally:
        network.stop()


@pytest.mark.parametrize( 'factory', [ 'proc', 'cfs', 'custom' ] )
def testExplicitPinning( net, factory ):
    "An explicit CLI or factory CPU wins and takes no automatic turn."
    allowed = os.sched_getaffinity( net.addHost( 'base' ).pid )
    core = max( allowed )
    net.autoPinCpus = True
    cls = ( custom( Host, cores=core ) if factory == 'custom' else
            customClass( HOSTS, '%s,cores=%d' % ( factory, core ), 'host' ) )
    fixed = net.addHost( 'fixed', cls=cls )
    assert os.sched_getaffinity( fixed.pid ) == { core }
    assert net.nextCore == 0
    auto = net.addHost( 'auto' )
    assert os.sched_getaffinity( auto.pid ) == { min( allowed ) }
    assert net.nextCore == 1


def testFailedPinningTurn( net ):
    "A factory that fails after creating its host takes no turn."
    def fail( name, **params ):
        Host( name, **params )
        raise RuntimeError( 'factory failed' )

    net.autoPinCpus = True
    with pytest.raises( RuntimeError, match='factory failed' ):
        net.addHost( 'h1', cls=fail )
    assert net.nextCore == 0


def testRestrictedPinning( net ):
    "Choose CPUs after delegation. An exempt host takes no turn."
    first = net.addHost( 'first' )
    allowed = sorted( os.sched_getaffinity( first.pid ) - { 0 } )
    if len( allowed ) < 2:
        pytest.skip( 'need two nonzero CPUs' )
    low, high = allowed[ 0 ], allowed[ -1 ]
    first.setCPUs( low )
    parent = Path( first.cgroupPath ).parent
    ( parent / 'cpuset.cpus' ).write_text( '%d,%d' % ( low, high ) )
    net.autoPinCpus = True
    for i, core in enumerate( ( low, high, low ) ):
        if i == 1:
            net.addHost( 'nat0', cls=NAT )
        if i == 2:
            explicit = net.addHost( 'fixed', cores=high )
            assert os.sched_getaffinity( explicit.pid ) == { high }
        host = net.addHost( 'h%d' % i, cpu=.25 )
        leaf = Path( host.cgroupPath )
        assert host.cmd( 'grep Cpus_allowed_list /proc/self/status' ).split()[ -1 ] == str( core )
        assert ( leaf / 'cpu.max' ).read_text().strip() == '%d 100000' % ( 25000 * numCores() )
    with pytest.raises( ValueError ):
        host.setCPUs( high, mems=99999 )
    with pytest.raises( ValueError ):
        host.setCPUs( '' )
    assert ( leaf / 'cpuset.cpus' ).read_text().strip() == str( low )


def testQuotaValidation( net ):
    host = net.addHost( 'h1', cpu=.1 )
    limit = Path( host.cgroupPath ) / 'cpu.max'
    before = limit.read_text()
    for invalid in ( -.5, -2, 0, .0001 / numCores() ):
        with pytest.raises( ValueError ):
            host.setCPUFrac( invalid )
        assert limit.read_text() == before
    for period in ( 500, 0, -5, 2000000 ):
        host.period_us = period
        for share in ( 1 / numCores(), -1 ):
            with pytest.raises( ValueError ):
                host.setCPUFrac( share )
            assert limit.read_text() == before


def testSmallShare( net ):
    host = net.addHost( 'h1' )
    assert host.cfsInfo( .001 / numCores() ) == ( 1000000, 1000 )


def testPositionalCompatibility():
    host = CPULimitedHost( 'h1', 'cfs' )
    try:
        first = min( os.sched_getaffinity( host.pid ) )
        host.config( .25, [ first ] )
        leaf = Path( host.cgroupPath )
        assert ( leaf / 'cpu.max' ).read_text().strip() == '%d 100000' % ( 25000 * numCores() )
        assert ( leaf / 'cpuset.cpus' ).read_text().strip() == str( first )
    finally:
        host.terminate()


def testDelayedSample( net ):
    host = net.addHost( 'h1', cpu=.1 )
    stats = [ dict( usage_usec=0 ), dict( usage_usec=1000000 ) ]
    with patch.object( host, 'cpuStat', side_effect=stats ), \
         patch( 'mininet.net.sleep' ), patch( 'mininet.net.monotonic', side_effect=[ 10, 12 ] ):
        assert net.runCpuLimitTest( .1, duration=1 ) == [ 50 / numCores() ]


def testInterruptedSample( net ):
    host = net.addHost( 'h1', cpu=.1, privatePids=True )
    host.cmd( 'sleep 60 &' )
    service = host.lastPid
    members = Path( host.cgroupPath ) / 'cgroup.procs'
    before = set( members.read_text().split() )
    with patch( 'mininet.net.sleep', side_effect=KeyboardInterrupt ), \
         pytest.raises( KeyboardInterrupt ):
        net.runCpuLimitTest( .1, duration=1 )
    assert set( members.read_text().split() ) == before
    assert host.cmd( 'jobs -p' ).strip() == str( service )


def testNoWorkerOnRefusal( net ):
    host = net.addHost( 'h1', cpu=.1 )
    net.addHost( 'h2' )
    with patch.object( host, 'cmd' ) as cmd, patch.object( host, 'popen' ) as popen, \
         pytest.raises( ValueError, match='has no CPU limit' ):
        net.runCpuLimitTest( .1, duration=1 )
    cmd.assert_not_called()
    popen.assert_not_called()


def testGuestRefusal( net, tmp_path ):
    image = tmp_path / 'image'
    image.touch()
    net.addHost( 'vm1', cls=QEMU, image=image, executable='/bin/false',
                 firmware=image, cpu=.1 )
    with pytest.raises( ValueError, match='VM' ):
        net.runCpuLimitTest( .1, duration=1 )
