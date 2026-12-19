#!/usr/bin/env python3

"""
cpu.py: test iperf bandwidth for varying cpu limits

Since we are limiting the hosts (only), we should expect the iperf
processes to be affected, as well as any system processing which is
billed to the hosts.

The two hosts get 1.0, 0.8, 0.6, 0.4 and 0.2 CPUs in all, whatever
the number of CPUs of the machine. One iperf client uses at most one
CPU, and less where the kernel does not bill the packet processing to
it (CONFIG_IRQ_TIME_ACCOUNTING). So each limit makes the hosts CPU
bound. A limit given as a fixed fraction of all CPUs would not: on a
machine with many CPUs, it gives each host more than iperf can use.

It would also be nice to have a better handle on limiting packet
processing cycles. It's not entirely clear to me how those are
billed to user or system processes if we are using OVS with a kernel
datapath. With a user datapath, they are easier to account for, but
overall performance is usually lower.

Although the iperf client uses more CPU and should be CPU bound (?),
we measure the received data at the server since the client transmit
rate includes buffering.
"""

from mininet.net import Mininet
from mininet.node import Host
from mininet.topolib import TreeTopo
from mininet.util import custom, numCores, waitListening
from mininet.log import setLogLevel, info

def bwtest( cpuLimits, period_us=100000, seconds=10 ):
    """Example/test of link and CPU bandwidth limits
       cpu: cpu limit as fraction of overall CPU time"""

    topo = TreeTopo( depth=1, fanout=2 )

    info( '*** Testing with cfs bandwidth limiting\n' )
    results = []
    for cpu in cpuLimits:
        # Split the total CPU budget between the two hosts.
        host = custom( Host, period_us=period_us, cpu=.5 * cpu )
        net = Mininet( topo=topo, host=host, waitConnected=True )
        try:
            net.start()
            net.pingAll()
            client, server = net.hosts
            info( '*** Starting iperf with %d%% of CPU allocated to hosts\n' %
                  ( 100.0 * cpu ) )
            # We measure at the server because it doesn't include
            # the client's buffer fill rate
            with server.popen( 'iperf -yc -s -p 5001' ) as popen:
                try:
                    waitListening( client, server, 5001 )
                    client.cmd( 'iperf -yc -t %s -c %s' % ( seconds, server.IP() ) )
                    # Older iperf versions also report the empty probe.
                    bps = 0
                    while not bps:
                        result = popen.stdout.readline().decode().split( ',' )
                        bps = float( result[ -1 ] )
                    results.append( ( cpu, bps ) )
                finally:
                    popen.terminate()
        finally:
            net.stop()
    return { 'cfs': results }


def dump( results ):
    "Dump results"

    fmt = '%s\t%s\t%s\n'

    info( '\n' )
    info( fmt % ( 'sched', 'cpu', 'received bits/sec' ) )

    for sched in sorted( results.keys() ):
        entries = results[ sched ]
        for cpu, bps in entries:
            pct = '%.1f%%' % ( cpu * 100 )
            mbps = '%.2e' % bps
            info( fmt % ( sched, pct, mbps ) )


if __name__ == '__main__':
    setLogLevel( 'info' )
    # These are the limits for the hosts/iperfs, as fractions of all
    # CPUs - the rest is for system processes
    limits = [ cpus / numCores() for cpus in ( 1.0, .8, .6, .4, .2 ) ]
    out = bwtest( limits )
    dump( out )
