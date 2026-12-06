#!/usr/bin/env python3

"""TRIAL ONLY: what an FRR router costs in a Docker host of Containernet
and in a plain Mininet host (a network namespace, no container). Runs as
root on a throwaway machine, one run per call:

    measure.py clean
    measure.py <kind> <n>          kind: EA EP A B C, n routers in a ring
    measure.py svc <A|P> <prog>    prog: none dnsmasq kea dhcpcd unbound tayga
    measure.py report

EA, EP: n Docker hosts from the router image or n plain hosts, no FRR.
A: FRR in Docker hosts from the router image, started as internetinabox.py
   starts it.
B: FRR of the router image, unpacked once to ROOTS, in plain hosts: chroot
   from the network and mount namespace of the host, private /etc/frr,
   /run, /var/log/frr and /var/lib/frr per router.
C: FRR of this machine (apt) in plain hosts, the same private directories.
svc: one instance of a program of the lab in a Docker host (A) or in a
   plain host from the unpacked image (P), next to one plain host.

Each run appends one JSON line to RESULTS, report prints the tables.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from ipaddress import ip_network

FRR_IMAGE = 'containernet_example:frr2'
DEB_IMAGE = 'containernet_example:debian13'
ROOTS = { FRR_IMAGE: '/srv/trial/frr2', DEB_IMAGE: '/srv/trial/debian13' }
WORK = '/tmp/trial'
RESULTS = WORK + '/results.jsonl'
REF = WORK + '/ref'
FRRD = { 'watchfrr', 'zebra', 'mgmtd', 'bgpd', 'isisd', 'staticd' }
SVC = { 'dnsmasq', 'kea-dhcp6', 'dhcpcd', 'unbound', 'tayga' }
MEMKEYS = ( 'MemTotal', 'MemFree', 'MemAvailable', 'Cached', 'Shmem',
            'Slab', 'SReclaimable', 'SUnreclaim', 'KernelStack',
            'PageTables' )
T0 = time.time()


def log( *args ):
    print( *args, flush=True )


def meminfo():
    with open( '/proc/meminfo' ) as f:
        return { l.split( ':' )[ 0 ]: int( l.split()[ 1 ] ) for l in f }


def drop():
    "Drop the clean page cache, so that MemAvailable moves less"
    os.sync()
    with open( '/proc/sys/vm/drop_caches', 'w' ) as f:
        f.write( '3\n' )


def category( pid, comm, cmdline, cgroup ):
    if pid == os.getpid():
        return 'python'
    if comm in FRRD:
        return 'frr'
    if comm in SVC:
        return 'svc'
    if comm.startswith( 'containerd-shim' ):
        return 'shim'
    if comm in ( 'dockerd', 'containerd' ):
        return comm
    if comm == 'docker':
        return 'dockercli'  # the docker exec -it of each Docker host
    if 'mininet:' in cmdline or '/docker' in cgroup:
        return 'nodeshell'  # the shell of a node, the rest of a container
    if not cmdline:
        return 'kthread'
    return 'other'


def procs():
    "{ pid: ( category, comm, PSS kB, CPU ticks ) } of all processes"
    out = {}
    for pid in filter( str.isdigit, os.listdir( '/proc' ) ):
        d = '/proc/%s/' % pid
        try:
            with open( d + 'stat' ) as f:
                st = f.read()
            comm = st[ st.index( '(' ) + 1:st.rindex( ')' ) ]
            fields = st[ st.rindex( ')' ) + 2: ].split()
            ticks = int( fields[ 11 ] ) + int( fields[ 12 ] )
            with open( d + 'cmdline', 'rb' ) as f:
                cmdline = f.read().replace( b'\0', b' ' ).decode( errors='replace' )
            with open( d + 'cgroup' ) as f:
                cgroup = f.read()
            pss = 0
            with open( d + 'smaps_rollup' ) as f:
                for l in f:
                    if l.startswith( 'Pss:' ):
                        pss = int( l.split()[ 1 ] )
                        break
        except ( OSError, ValueError ):
            continue
        out[ int( pid ) ] = ( category( int( pid ), comm, cmdline, cgroup ),
                              comm, pss, ticks )
    return out


def bycat( ps ):
    cats = {}
    for c, _, pss, _ in ps.values():
        s = cats.setdefault( c, [ 0, 0 ] )
        s[ 0 ] += pss
        s[ 1 ] += 1
    return cats


def toKiB( text ):
    "35.2MiB -> 36044"
    num, unit = re.match( r'([\d.]+)\s*([A-Za-z]*)', text ).groups()
    f = { 'B': 1 / 1024, 'KiB': 1, 'kB': 1000 / 1024, 'MiB': 1024,
          'MB': 1e6 / 1024, 'GiB': 1024 ** 2, 'GB': 1e9 / 1024 }[ unit ]
    return int( float( num ) * f )


def containers( net ):
    "Sum of the cgroup memory of the Docker hosts, and of docker stats"
    from mininet.node import Docker
    pids = [ n.pid for n in net.values() if isinstance( n, Docker ) ]
    if not pids:
        return None
    cg = { 'current': 0, 'anon': 0, 'file': 0, 'kernel': 0 }
    for pid in pids:
        with open( '/proc/%d/cgroup' % pid ) as f:
            path = '/sys/fs/cgroup' + f.read().split( '::' )[ -1 ].strip()
        with open( path + '/memory.current' ) as f:
            cg[ 'current' ] += int( f.read() ) // 1024
        with open( path + '/memory.stat' ) as f:
            for l in f:
                k, v = l.split()
                if k in cg:
                    cg[ k ] += int( v ) // 1024
    out = subprocess.run( [ 'docker', 'stats', '--no-stream', '--format',
                            '{{.Name}} {{.MemUsage}}' ],
                          capture_output=True, text=True ).stdout
    cg[ 'stats' ] = sum( toKiB( l.split()[ 1 ] ) for l in out.splitlines()
                         if l.startswith( 'mn.' ) )
    cg[ 'n' ] = len( pids )
    return cg


def sample( tag, net=None ):
    drop()
    m = meminfo()
    rec = { 'tag': tag, 't': round( time.time() - T0, 1 ),
            'mem': { k: m[ k ] for k in MEMKEYS },
            'used': m[ 'MemTotal' ] - m[ 'MemAvailable' ],
            'pss': bycat( procs() ) }
    if net is not None:
        rec[ 'cgroup' ] = containers( net )
    free = subprocess.run( [ 'free', '-m' ], capture_output=True,
                           text=True ).stdout.splitlines()[ 1 ]
    log( 'SAMPLE', ' '.join( sys.argv[ 1: ] ), tag, 'free:', free )
    log( 'SAMPLE', ' '.join( sys.argv[ 1: ] ), tag, json.dumps( rec ) )
    return rec


def cpu( seconds=10 ):
    "CPU use of the machine and per category over seconds"
    def stat():
        with open( '/proc/stat' ) as f:
            v = [ int( x ) for x in f.readline().split()[ 1: ] ]
        return sum( v ), v[ 3 ] + v[ 4 ]
    p1, ( t1, i1 ) = procs(), stat()
    time.sleep( seconds )
    p2, ( t2, i2 ) = procs(), stat()
    cats = {}
    for pid, ( c, _, _, ticks ) in p2.items():
        if pid in p1:
            cats[ c ] = cats.get( c, 0 ) + ticks - p1[ pid ][ 3 ]
    hz = os.sysconf( 'SC_CLK_TCK' )
    rec = { 'busy_pct': round( 100 * ( 1 - ( i2 - i1 ) / ( t2 - t1 ) ), 2 ),
            'cat_cores': { c: round( t / hz / seconds, 3 )
                           for c, t in cats.items() if t } }
    log( 'CPU', ' '.join( sys.argv[ 1: ] ), json.dumps( rec ) )
    log( subprocess.run( [ 'top', '-b', '-n', '1', '-w', '200' ],
                         capture_output=True, text=True ).stdout[ :2500 ] )
    return rec


def killLeft():
    """Kill the FRR and service processes that are left in a network
       namespace of a node, return their count"""
    host = os.readlink( '/proc/1/ns/net' )

    def inNode( pid ):
        try:
            return os.readlink( '/proc/%d/ns/net' % pid ) != host
        except OSError:
            return False
    left = [ pid for pid, ( c, *_ ) in procs().items()
             if c in ( 'frr', 'svc' ) and inNode( pid ) ]
    for pid in left:
        try:
            os.kill( pid, 9 )
        except OSError:
            pass
    time.sleep( 1 if left else 0 )
    return left


def clean():
    subprocess.call( [ 'mn', '-c' ], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL )
    ids = subprocess.run( [ 'docker', 'ps', '-aq', '--filter',
                            'label=com.containernet' ],
                          capture_output=True, text=True ).stdout.split()
    if ids:
        subprocess.call( [ 'docker', 'rm', '-f' ] + ids,
                         stdout=subprocess.DEVNULL )
    log( 'CLEAN containers=%d killed=%d' % ( len( ids ), len( killLeft() ) ) )


def base():
    """Wait until MemAvailable is back near the value of the first run.
       Return ( reference, now ) in kB"""
    os.makedirs( WORK, exist_ok=True )
    drop()
    now = meminfo()[ 'MemAvailable' ]
    if not os.path.exists( REF ):
        with open( REF, 'w' ) as f:
            f.write( str( now ) )
    with open( REF ) as f:
        ref = int( f.read() )
    end = time.time() + 90
    while now < ref - 50 * 1024 and time.time() < end:
        time.sleep( 5 )
        drop()
        now = meminfo()[ 'MemAvailable' ]
    log( 'BASE %s ref=%d now=%d diff=%d kB' % ( ' '.join( sys.argv[ 1: ] ),
                                                ref, now, now - ref ) )
    return ref, now


# The topology: n routers in a ring, three AS of contiguous blocks. IS-IS
# and iBGP inside an AS (the first router of a block is the route reflector
# of the others), eBGP on the three links between the blocks. IPv4 and IPv6
# for each session, as in internetinabox.py.

def ring( n ):
    """routers: [ ( name, asn, lo4, lo6, isReflector ) ],
       links: [ ( a, b, v4 net, v6 net ) ], expected ( BGP, IS-IS )"""
    sizes = [ n // 3 + ( k < n % 3 ) for k in range( 3 ) ]
    routers = []
    for k, size in enumerate( sizes ):
        for j in range( size ):
            i = len( routers ) + 1
            routers.append( ( 'r%d' % i, 65001 + k, '10.255.0.%d' % i,
                              'fd00:ff::%d' % i, j == 0 ) )
    links = [ ( routers[ i ][ 0 ], routers[ ( i + 1 ) % n ][ 0 ],
                '10.10.%d.0/30' % i, 'fd00:10:%d::/64' % i )
              for i in range( n ) ]
    # Each session counts at both ends, IPv4 and IPv6
    bgp = sum( 4 * ( s - 1 ) for s in sizes ) + 4 * 3
    isis = sum( 2 * ( s - 1 ) for s in sizes )
    return routers, links, ( bgp, isis )


def frrConf( r, routers, intfs ):
    "The frr.conf of router r, in the style of internetinabox.frrConf()"
    name, asn, lo4, lo6, rr = r
    info = { x[ 0 ]: x for x in routers }
    mates = [ x for x in routers if x[ 1 ] == asn and x[ 0 ] != name ]
    isis = 'AS%d' % asn
    out = [ 'frr defaults traditional', 'hostname ' + name,
            'log file /var/log/frr/frr.log informational' ]
    nets = [ lo4 + '/32', lo6 + '/128' ]
    nbrs = []  # ( address, remote AS, iBGP, reflector client )
    for intf, net4, net6, peer, peer4, peer6, _ in intfs[ name ]:
        out.append( 'interface ' + intf )
        nets += [ net4, net6 ]
        if info[ peer ][ 1 ] == asn:
            out += [ ' ip router isis ' + isis, ' ipv6 router isis ' + isis,
                     ' isis network point-to-point' ]
        else:
            nbrs += [ ( a, info[ peer ][ 1 ], False, False )
                      for a in ( peer4, peer6 ) ]
    d = ''.join( '%03d' % int( o ) for o in lo4.split( '.' ) )
    out += [ 'interface lo', ' ip router isis ' + isis,
             ' ipv6 router isis ' + isis, ' isis passive',
             'router isis ' + isis, ' is-type level-2-only',
             ' metric-style wide',
             ' net 49.0001.%s.%s.%s.00' % ( d[ :4 ], d[ 4:8 ], d[ 8: ] ) ]
    for m in ( mates if rr else [ x for x in mates if x[ 4 ] ] ):
        nbrs += [ ( m[ 2 ], asn, True, rr ), ( m[ 3 ], asn, True, rr ) ]
    out += [ 'router bgp %d' % asn, ' bgp router-id ' + lo4,
             ' no bgp ebgp-requires-policy', ' no bgp default ipv4-unicast',
             ' timers bgp 3 9' ]
    for addr, remote, ibgp, _ in nbrs:
        out += [ ' neighbor %s remote-as %d' % ( addr, remote ),
                 ' neighbor %s advertisement-interval 0' % addr ]
        if ibgp:
            out.append( ' neighbor %s update-source lo' % addr )
    for family, colon in ( 'ipv4', False ), ( 'ipv6', True ):
        out.append( ' address-family %s unicast' % family )
        out += [ '  network ' + n for n in nets if ( ':' in n ) == colon ]
        for addr, _, ibgp, client in nbrs:
            if ( ':' in addr ) == colon:
                out.append( '  neighbor %s activate' % addr )
                if ibgp:
                    out.append( '  neighbor %s next-hop-self' % addr )
                if client:
                    out.append( '  neighbor %s route-reflector-client'
                                % addr )
        out.append( ' exit-address-family' )
    return '\n'.join( out ) + '\n'


def put( node, path, files ):
    "Write files { name: text } into the directory path of a Docker host"
    data = io.BytesIO()
    with tarfile.open( fileobj=data, mode='w' ) as tar:
        for name, text in files.items():
            raw = text.encode()
            entry = tarfile.TarInfo( name )
            entry.size, entry.mode = len( raw ), 0o644
            tar.addfile( entry, io.BytesIO( raw ) )
    node.dcli.put_archive( node.did, path, data.getvalue() )


def chrootMounts( root ):
    """The mounts that a plain host needs before chroot into the unpacked
       image: its own mount namespace exists already (mnexec -n)"""
    return [ 'mount -t proc proc %s/proc' % root,
             'mount --rbind /sys %s/sys' % root,
             'mount --rbind /dev %s/dev' % root,
             'mount -t tmpfs tmpfs %s/run' % root,
             'mount -t tmpfs tmpfs %s/tmp' % root ]


def sh( node, cmds ):
    "Run the commands in node, stop at the first failure, log the output"
    out = node.cmd( ' && '.join( cmds ) + ' && echo SHOK' )
    if 'SHOK' not in out:
        log( 'FAIL in %s: %s\n%s' % ( node.name, cmds, out ) )
        raise SystemExit( 1 )


def startFrr( kind, node, conf ):
    "Start FRR in node as kind A, B or C. Returns the vtysh prefix"
    vtysh = 'service integrated-vtysh-config\n'
    if kind == 'A':
        # As internetinabox.configure()
        put( node, '/etc/frr', { 'frr.conf': conf, 'vtysh.conf': vtysh } )
        node.cmd( "sed -i -e 's/^bgpd=no/bgpd=yes/' "
                  "-e 's/^isisd=no/isisd=yes/' /etc/frr/daemons" )
        node.cmd( '/usr/lib/frr/frrinit.sh start' )
        return ''
    root = ROOTS[ FRR_IMAGE ] if kind == 'B' else ''
    etc = '%s/%s/etc' % ( WORK, node.name )
    shutil.rmtree( etc, ignore_errors=True )
    shutil.copytree( root + '/etc/frr', etc )
    with open( etc + '/daemons' ) as f:
        daemons = f.read()
    daemons = re.sub( r'^(bgpd|isisd)=no', r'\1=yes', daemons, flags=re.M )
    for name, text in ( 'daemons', daemons ), ( 'frr.conf', conf ), \
                      ( 'vtysh.conf', vtysh ):
        with open( '%s/%s' % ( etc, name ), 'w' ) as f:
            f.write( text )
    ch = 'chroot %s ' % root if root else ''
    cmds = chrootMounts( root ) if root else []
    cmds.append( 'mount --bind %s %s/etc/frr' % ( etc, root ) )
    for d in '/run/frr', '/var/log/frr', '/var/lib/frr':
        cmds += [ 'mkdir -p ' + root + d,
                  'mount -t tmpfs tmpfs ' + root + d ]
    cmds += [ ch + 'chown frr:frr /run/frr /var/log/frr /var/lib/frr',
              ch + '/usr/lib/frr/frrinit.sh start' ]
    sh( node, cmds )
    return ch


def routing( net, names, pre ):
    "( Established BGP sessions, IS-IS adjacencies Up ) of all routers"
    up = adj = 0
    for name in names:
        try:
            afs = json.loads( net[ name ].cmd(
                pre + "vtysh -c 'show bgp summary json'" ) ).values()
        except ValueError:
            afs = []
        up += sum( p.get( 'state' ) == 'Established' for af in afs
                   if isinstance( af, dict )
                   for p in af.get( 'peers', {} ).values() )
        adj += len( re.findall( r'\bUp\b', net[ name ].cmd(
            pre + "vtysh -c 'show isis neighbor'" ) ) )
    return up, adj


def settle( rec, net, interval=15, count=3, wait=15 ):
    time.sleep( wait )
    rec[ 'samples' ] = []
    for i in range( count ):
        if i:
            time.sleep( interval )
        rec[ 'samples' ].append( sample( 'settled%d' % ( i + 1 ), net ) )
    rec[ 'cpu' ] = cpu()


def stop( rec, net ):
    """net.stop() as a user does it, then count the FRR and service
       processes that it left"""
    start = time.time()
    net.stop()
    rec[ 'stop_s' ] = round( time.time() - start, 1 )
    rec[ 'leftover' ] = len( killLeft() )
    log( 'STOP %s %.1f s, leftover FRR or service processes: %d'
         % ( ' '.join( sys.argv[ 1: ] ), rec[ 'stop_s' ], rec[ 'leftover' ] ) )


def save( rec ):
    with open( RESULTS, 'a' ) as f:
        f.write( json.dumps( rec ) + '\n' )
    log( 'RESULT', json.dumps( { k: v for k, v in rec.items()
                                 if k not in ( 'samples', 'before' ) } ) )


def routers( kind, n ):
    from mininet.net import Containernet
    rec = { 'kind': kind, 'n': n }
    rec[ 'ref' ], rec[ 'base' ] = base()
    rec[ 'before' ] = sample( 'before' )
    rlist, links, expected = ring( n )
    start = time.time()
    net = Containernet( controller=None )
    for r in rlist:
        if kind in ( 'A', 'EA' ):
            # As internetinabox.addNodes(): zebra and mgmtd need SYS_ADMIN
            net.addDocker( r[ 0 ], dimage=FRR_IMAGE, ip=None,
                           network_mode='none', cap_add=[ 'sys_admin' ] )
        else:
            net.addHost( r[ 0 ], ip=None )
    intfs = {}
    for a, b, v4, v6 in links:
        n4, n6 = ip_network( v4 ), ip_network( v6 )
        link = net.addLink( a, b, params1={ 'ip': '%s/30' % n4[ 1 ] },
                            params2={ 'ip': '%s/30' % n4[ 2 ] } )
        # ( interface, v4 net, v6 net, peer, peer v4, peer v6, own v6 )
        intfs.setdefault( a, [] ).append(
            ( link.intf1.name, v4, v6, b, str( n4[ 2 ] ), str( n6[ 2 ] ),
              str( n6[ 1 ] ) ) )
        intfs.setdefault( b, [] ).append(
            ( link.intf2.name, v4, v6, a, str( n4[ 1 ] ), str( n6[ 1 ] ),
              str( n6[ 2 ] ) ) )
    net.start()
    for name, _, lo4, lo6, _ in rlist:
        cmds = [ 'ip link set lo up',
                 'sysctl -qw net.ipv4.ip_forward=1 '
                 'net.ipv6.conf.all.forwarding=1 '
                 'net.ipv6.conf.all.keep_addr_on_down=1',
                 'ip address add %s/32 dev lo' % lo4,
                 'ip -6 address add %s/128 dev lo' % lo6 ]
        cmds += [ 'ip -6 address add %s/64 dev %s nodad' % ( x[ 6 ], x[ 0 ] )
                  for x in intfs[ name ] ]
        out = net[ name ].netCmd( ' && '.join( cmds ) + ' && echo SHOK' )
        if 'SHOK' not in out:
            log( 'FAIL address setup of %s: %s' % ( name, out ) )
            raise SystemExit( 1 )
    rec[ 'create_s' ] = round( time.time() - start, 1 )
    log( 'TIME %s %d: create and start of the nodes %.1f s'
         % ( kind, n, rec[ 'create_s' ] ) )
    if kind in ( 'A', 'B', 'C' ):
        start = time.time()
        pre = ''
        for r in rlist:
            pre = startFrr( kind, net[ r[ 0 ] ], frrConf( r, rlist, intfs ) )
        rec[ 'frr_start_s' ] = round( time.time() - start, 1 )
        names = [ r[ 0 ] for r in rlist ]
        polls = 0
        while True:
            got = routing( net, names, pre )
            polls += 1
            if got == expected or time.time() - start > 240:
                break
        rec[ 'up_s' ] = round( time.time() - start, 1 )
        rec[ 'routing' ] = { 'got': got, 'expected': expected,
                             'polls': polls }
        log( 'TIME %s %d: FRR start %.1f s, routing %s of %s after %.1f s '
             '(%d polls)' % ( kind, n, rec[ 'frr_start_s' ], got, expected,
                              rec[ 'up_s' ], polls ) )
        version = net[ names[ 0 ] ].cmd(
            pre + "vtysh -c 'show version'" ).strip().splitlines()
        rec[ 'version' ] = version[ 0 ] if version else '?'
        log( 'VERSION %s %s' % ( kind, rec[ 'version' ] ) )
        if got != expected:
            log( 'FAIL routing of %s %d is not up' % ( kind, n ) )
            log( net[ names[ 0 ] ].cmd( pre + "vtysh -c 'show bgp summary'"
                                        " -c 'show isis neighbor'" ) )
            stop( rec, net )
            raise SystemExit( 1 )
    if kind in ( 'B', 'C', 'EP' ):
        log( 'HOSTNAME seen in plain host r1: %s'
             % net[ 'r1' ].cmd( 'hostname' ).strip() )
    settle( rec, net if kind in ( 'A', 'EA' ) else None )
    if 'routing' in rec:
        rec[ 'routing' ][ 'after' ] = routing(
            net, [ r[ 0 ] for r in rlist ], pre )
        log( 'ROUTING after the samples: %s' % ( rec[ 'routing' ][ 'after' ], ) )
    stop( rec, net )
    save( rec )


# One program of the lab, with a minimal configuration
SVCCONF = {
    'kea': { 'kea.json': json.dumps( { 'Dhcp6': {
        'interfaces-config': { 'interfaces': [ 'svc-eth0' ] },
        'lease-database': { 'type': 'memfile', 'persist': False },
        'subnet6': [ { 'id': 1, 'subnet': 'fd00:9::/64',
                       'interface': 'svc-eth0',
                       'pools': [ { 'pool': 'fd00:9::100-fd00:9::1ff' } ]
                       } ] } } ) },
    'dhcpcd': { 'dhcpcd.conf': 'ipv6only\nnoipv6rs\nnodev\nscript /bin/true\n'
                'logfile /tmp/dhcpcd.log\nallowinterfaces svc-eth0\n'
                'interface svc-eth0\nia_na 1\n' },
    'unbound': { 'unbound.conf': 'server:\n  interface: 10.9.0.1\n'
                 '  access-control: 10.9.0.0/24 allow\n'
                 '  username: ""\n  chroot: ""\n  pidfile: ""\n'
                 '  do-ip6: no\n  module-config: "dns64 iterator"\n'
                 '  dns64-prefix: 64:ff9b::/96\n' },
    'tayga': { 'tayga.conf': 'tun-device nat64\nipv4-addr 192.168.255.1\n'
               'prefix 2001:db8:64::/96\ndynamic-pool 192.168.255.0/24\n'
               'data-dir /var/lib/tayga\n' },
}
SVCSTART = {
    'dnsmasq': 'dnsmasq --conf-file=/dev/null --no-resolv '
               '--interface=svc-eth0 --dhcp-leasefile=/tmp/leases '
               '--dhcp-range=10.9.0.100,10.9.0.199,1h --enable-ra '
               '--dhcp-range=::,constructor:svc-eth0,ra-only',
    'kea': "sh -c 'mkdir -p /run/kea /var/lib/kea && exec kea-dhcp6 -c "
           "/etc/trial/kea.json > /tmp/kea.log 2>&1' &",
    'dhcpcd': 'dhcpcd -b -f /etc/trial/dhcpcd.conf',
    'unbound': 'unbound -c /etc/trial/unbound.conf',
    'tayga': "sh -c 'mkdir -p /var/lib/tayga && tayga --mktun -c "
             "/etc/trial/tayga.conf && tayga -c /etc/trial/tayga.conf'",
}
COMM = { 'kea': 'kea-dhcp6' }
LOGS = { 'kea': '/tmp/kea.log', 'dhcpcd': '/tmp/dhcpcd.log' }


def svc( mode, prog ):
    from mininet.net import Containernet
    rec = { 'kind': 'svc' + mode, 'n': prog }
    rec[ 'ref' ], rec[ 'base' ] = base()
    rec[ 'before' ] = sample( 'before' )
    image = DEB_IMAGE if prog == 'dnsmasq' else FRR_IMAGE
    root = ROOTS[ image ]
    files = SVCCONF.get( prog, {} )
    if mode == 'P':
        os.makedirs( root + '/etc/trial', exist_ok=True )
        for name, text in files.items():
            with open( '%s/etc/trial/%s' % ( root, name ), 'w' ) as f:
                f.write( text )
    start = time.time()
    net = Containernet( controller=None )
    if mode == 'A':
        net.addDocker( 'svc', dimage=image, ip=None, network_mode='none',
                       cap_add=[] if prog == 'dnsmasq' else [ 'sys_admin' ],
                       devices=[ '/dev/net/tun:/dev/net/tun:rw' ]
                       if prog == 'tayga' else [] )
    else:
        net.addHost( 'svc', ip=None )
    net.addHost( 'peer', ip=None )
    net.addLink( 'svc', 'peer', params1={ 'ip': '10.9.0.1/24' },
                 params2={ 'ip': '10.9.0.2/24' } )
    net.start()
    svcNode = net[ 'svc' ]
    # dhcpcd sets promote_secondaries, /proc/sys is read-only in a
    # container: as internetinabox.delegate()
    svcNode.netCmd( 'ip link set lo up && ip -6 address add fd00:9::1/64 '
                    'dev svc-eth0 nodad && sysctl -qw '
                    'net.ipv4.conf.svc-eth0.promote_secondaries=1' )
    if prog != 'none':
        if mode == 'A':
            svcNode.cmd( 'mkdir -p /etc/trial' )
            if files:
                put( svcNode, '/etc/trial', files )
            ch = ''
        else:
            sh( svcNode, chrootMounts( root ) )
            ch = 'chroot %s ' % root
        cmd = SVCSTART[ prog ]
        if cmd.endswith( '&' ):
            svcNode.cmd( ch + cmd )
        else:
            log( svcNode.cmd( ch + cmd ) )
    rec[ 'create_s' ] = round( time.time() - start, 1 )
    time.sleep( 3 )
    if prog != 'none':
        comm = COMM.get( prog, prog )
        running = [ p for p in procs().values() if p[ 1 ] == comm ]
        log( 'SVC %s %s: %d processes' % ( mode, prog, len( running ) ) )
        if not running:
            log( 'FAIL %s %s does not run: %s' % ( mode, prog, svcNode.cmd(
                '%scat %s' % ( ch, LOGS.get( prog, '/dev/null' ) ) ) ) )
            stop( rec, net )
            raise SystemExit( 1 )
    settle( rec, net if mode == 'A' else None, interval=5, wait=10 )
    stop( rec, net )
    save( rec )


def mean( xs ):
    return sum( xs ) / len( xs )


def report():
    "Print the tables in Markdown"
    with open( RESULTS ) as f:
        recs = [ json.loads( l ) for l in f ]
    rows = {}
    MB = 1024.0

    def pss( s, *cats ):
        return sum( s[ 'pss' ].get( c, [ 0, 0 ] )[ 0 ] for c in cats ) / MB

    def nproc( s, *cats ):
        return sum( s[ 'pss' ].get( c, [ 0, 0 ] )[ 1 ] for c in cats )

    def mem( s, k ):
        return s[ 'mem' ][ k ] / MB

    print( '\n## Per run (MB; rise = after settling minus before; '
           'mean of the 3 samples, the 3 values in brackets)\n' )
    print( '| run | base-ref | MemAvailable drop | FRR/svc PSS | helper PSS '
           '(shim+docker CLI+node shells) | dockerd+containerd rise | '
           'python rise | Slab/KernelStack/PageTables rise | cgroup current '
           '/ anon / docker stats | create s | FRR start s | routing up s '
           '| processes added | CPU busy % |' )
    print( '|' + '---|' * 14 )
    for r in recs:
        b, ss = r[ 'before' ], r[ 'samples' ]
        drops = [ ( b[ 'mem' ][ 'MemAvailable' ] - s[ 'mem' ][ 'MemAvailable' ] )
                  / MB for s in ss ]
        main = [ pss( s, 'frr', 'svc' ) - pss( b, 'frr', 'svc' )
                 for s in ss ]
        helper = [ pss( s, 'shim', 'dockercli', 'nodeshell' )
                   - pss( b, 'shim', 'dockercli', 'nodeshell' ) for s in ss ]
        engine = [ pss( s, 'dockerd', 'containerd' )
                   - pss( b, 'dockerd', 'containerd' ) for s in ss ]
        py = [ pss( s, 'python' ) - pss( b, 'python' ) for s in ss ]
        kern = [ mean( [ mem( s, k ) - mem( b, k ) for s in ss ] )
                 for k in ( 'Slab', 'KernelStack', 'PageTables' ) ]
        cg = ss[ -1 ].get( 'cgroup' )
        cgt = '%.0f / %.0f / %.0f' % ( cg[ 'current' ] / MB, cg[ 'anon' ] / MB,
                                       cg[ 'stats' ] / MB ) if cg else '-'
        added = mean( [ sum( v[ 1 ] for k, v in s[ 'pss' ].items()
                             if k != 'kthread' ) for s in ss ] ) - sum(
            v[ 1 ] for k, v in b[ 'pss' ].items() if k != 'kthread' )
        split = [ mean( [ pss( s, c ) - pss( b, c ) for s in ss ] )
                  for c in ( 'shim', 'dockercli', 'nodeshell' ) ]
        key = ( r[ 'kind' ], r[ 'n' ] )
        rows.setdefault( key, [] ).append( {
            'drop': mean( drops ), 'main': mean( main ),
            'helper': mean( helper ), 'shim': split[ 0 ],
            'dockercli': split[ 1 ], 'nodeshell': split[ 2 ],
            'engine': mean( engine ), 'py': mean( py ),
            'Slab': kern[ 0 ], 'KernelStack': kern[ 1 ],
            'PageTables': kern[ 2 ], 'cg': cg and cg[ 'current' ] / MB,
            'cganon': cg and cg[ 'anon' ] / MB,
            'stats': cg and cg[ 'stats' ] / MB, 'added': added } )
        fmt = lambda xs: '%.1f (%s)' % ( mean( xs ), ', '.join(
            '%.1f' % x for x in xs ) )
        print( '| %s %s #%d | %.0f | %s | %s | %s | %s | %s | %s | %s | %s '
               '| %s | %s | %.0f | %s |' % (
                   r[ 'kind' ], r[ 'n' ], len( rows[ key ] ),
                   ( r[ 'base' ] - r[ 'ref' ] ) / MB,
                   fmt( drops ), fmt( main ), fmt( helper ), fmt( engine ),
                   fmt( py ), '/'.join( '%.1f' % k for k in kern ), cgt,
                   r.get( 'create_s', '-' ), r.get( 'frr_start_s', '-' ),
                   r.get( 'up_s', '-' ), added, '%s (FRR %s cores)' % (
                       r[ 'cpu' ][ 'busy_pct' ],
                       r[ 'cpu' ][ 'cat_cores' ].get( 'frr', 0 ) ) ) )
    cols = ( 'drop', 'main', 'helper', 'shim', 'dockercli', 'nodeshell',
             'engine', 'py', 'Slab', 'KernelStack', 'PageTables', 'cg',
             'cganon', 'stats', 'added' )
    print( '\n## Per router: slope from 10 to 30 (MB per router), per round '
           'and the mean of the rounds\n' )
    print( '| kind | MemAvailable drop | FRR PSS | helper PSS | of it shim | '
           'docker CLI | node shells | dockerd+containerd | python | Slab | '
           'KernelStack | PageTables | cgroup current | cgroup anon | docker '
           'stats | processes |' )
    print( '|' + '---|' * 16 )
    for kind in 'EA', 'EP', 'A', 'B', 'C':
        los, his = rows.get( ( kind, 10 ), [] ), rows.get( ( kind, 30 ), [] )
        slopes = [ { k: None if hi[ k ] is None else
                     ( hi[ k ] - lo[ k ] ) / 20 for k in cols }
                   for lo, hi in zip( los, his ) ]
        if not slopes:
            print( '| %s | missing |' % kind )
            continue
        slopes.append( { k: None if slopes[ 0 ][ k ] is None else
                         mean( [ s[ k ] for s in slopes ] ) for k in cols } )
        for i, s in enumerate( slopes ):
            label = 'mean' if i == len( slopes ) - 1 else '#%d' % ( i + 1 )
            print( '| %s %s | %s |' % ( kind, label, ' | '.join(
                '-' if s[ k ] is None else '%.2f' % s[ k ] for k in cols ) ) )
    rows = { k: v[ -1 ] for k, v in rows.items() }
    print( '\n## One program: container (A) and plain host (P), MB. '
           'Program = MemAvailable drop minus the drop of the run "none"\n' )
    print( '| program | PSS A | PSS P | drop A | drop P | program A | '
           'program P |' )
    print( '|---|---|---|---|---|---|---|' )
    for prog in 'dnsmasq', 'kea', 'dhcpcd', 'unbound', 'tayga', 'none':
        a, p = rows.get( ( 'svcA', prog ) ), rows.get( ( 'svcP', prog ) )
        na, np_ = rows.get( ( 'svcA', 'none' ) ), rows.get( ( 'svcP', 'none' ) )
        cell = lambda r, k: '%.1f' % r[ k ] if r else 'missing'
        diff = lambda r, z: '%.1f' % ( r[ 'drop' ] - z[ 'drop' ] ) \
            if r and z else '-'
        print( '| %s | %s | %s | %s | %s | %s | %s |' % (
            prog, cell( a, 'main' ), cell( p, 'main' ), cell( a, 'drop' ),
            cell( p, 'drop' ), diff( a, na ), diff( p, np_ ) ) )


def main():
    os.makedirs( WORK, exist_ok=True )
    args = sys.argv[ 1: ]
    if args[ 0 ] == 'report':
        return report()
    from mininet.log import setLogLevel
    setLogLevel( 'warning' )
    if args[ 0 ] == 'clean':
        return clean()
    if args[ 0 ] == 'svc':
        return svc( args[ 1 ], args[ 2 ] )
    return routers( args[ 0 ], int( args[ 1 ] ) )


if __name__ == '__main__':
    main()
