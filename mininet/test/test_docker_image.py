"""Test the image and the container settings of Docker hosts: a failed
   pull raises, one that a registry refuses for a moment is tried again,
   a host without limits gets no update call, a host
   publishes no port on the addresses of the host by default, the stop
   signal reaches the main process of a container, security_opt and
   cap_add reach the container, rm=True removes only the container of
   the exact name, mn -c removes the anonymous volumes, and start() runs
   ENTRYPOINT and CMD of the image as Docker does."""

import io
import os
import shlex
import shutil
import signal
import tempfile
import time
import unittest
from itertools import count
from unittest import mock

import docker
import requests

from mininet.clean import cleanup
from mininet.net import Containernet
from mininet.node import Docker

IMAGE = 'containernet_example:debian13'
CMDIMAGE = 'containernet_cmd:test'
# A CMD in exec form with a space and quotes in an argument
CMDFILE = ( b'FROM containernet_example:debian13\n'
            b'CMD ["sh", "-c", "echo \'daemon off;\' > /tmp/cmd.out"]\n' )
# The same command as ENTRYPOINT, which leaves the image without a CMD
ENTRYFILE = CMDFILE.replace( b'CMD', b'ENTRYPOINT' )
# What Docker says when Docker Hub limits the rate, with its own status 500
REFUSED = ( 'failed to resolve reference "docker.io/library/cn:1": unexpected '
            'status from HEAD request to https://registry-1.docker.io/v2/'
            'library/cn/manifests/1: 429 Too Many Requests' )
# What it says when Docker Hub refuses a layer, in a progress line
LIMIT = ( 'error from registry: You have reached your unauthenticated pull rate '
          'limit. Sign in for a higher limit: '
          'https://www.docker.com/increase-rate-limit' )


class testDockerImage( unittest.TestCase ):
    "Test the image and the container settings of Docker hosts"

    @staticmethod
    def tearDown():
        cleanup()

    def testDebugEnvironment( self ):
        "Debug logging leaves out command and environment values"
        net = Containernet( controller=None )
        try:
            with self.assertLogs( 'mininet', level='DEBUG' ) as logs:
                net.addDocker( 'd1', dimage=IMAGE,
                               environment={ 'TOKEN': 'dummy-secret' } )
            self.assertNotIn( 'dummy-secret', ''.join( logs.output ) )
        finally:
            net.stop()

    def testPullFails( self ):
        "A failed pull of a missing image raises an error"
        # Only the image code runs: no container, no network
        d = Docker.__new__( Docker )
        d.d_client = docker.from_env()
        d.dcli = d.d_client.api
        # No registry listens on port 1, so the pull must fail
        with self.assertRaises( docker.errors.APIError ):
            d._check_image_exists( 'localhost:1/cn-missing:none', True )

    def testPullBreaks( self ):
        "A pull that fails after its start raises the message of the engine"
        d = Docker.__new__( Docker )
        d.d_client = docker.from_env()
        d.dcli = d.d_client.api
        with mock.patch.object( docker.APIClient, 'pull', return_value=iter( [
                { 'status': 'Pulling from cn-missing' },
                { 'error': 'no space left on device' } ] ) ):
            with self.assertRaisesRegex( docker.errors.APIError,
                                         'no space left on device' ):
                d._check_image_exists( 'localhost:1/cn-missing:none', True )

    def pull( self, *answers, image='cn:1', took=0 ):
        """Pull a missing image from an engine with these answers, each a
           list of progress lines or ( status, text ) of an error
           took: the seconds of each request
           returns: the error or None, the number of requests, the waits,
           the warnings"""
        def engineError( status, text ):
            response = requests.Response()
            response.status_code = status
            response.url = 'http+docker://localhost/images/create?fromImage=' + image
            return docker.errors.APIError( text, response, text )

        d = Docker.__new__( Docker )
        d.d_client = mock.Mock()
        d.d_client.images.get.side_effect = docker.errors.ImageNotFound( 'cn' )
        d.dcli = d.d_client.api
        d.dcli.pull.side_effect = [ a if isinstance( a, list ) else
                                    engineError( *a ) for a in answers ]
        failure = None
        with mock.patch( 'mininet.node.sleep' ) as sleep, \
                mock.patch( 'mininet.node.monotonic',
                            side_effect=count( 0, took ) ), \
                self.assertLogs( 'mininet', level='INFO' ) as logs:
            try:
                self.assertTrue( d._check_image_exists( image, True ) )
            except docker.errors.APIError as exc:
                failure = exc
        return ( failure, d.dcli.pull.call_count,
                 [ c.args[ 0 ] for c in sleep.call_args_list ],
                 [ r.getMessage() for r in logs.records
                   if r.levelname == 'WARNING' ] )

    def testPullRetry( self ):
        "A pull that the registry refuses twice succeeds with the third try"
        failure, requested, waits, lines = self.pull(
            ( 500, REFUSED ),
            [ { 'status': 'Pulling from library/cn' },
              { 'error': 'received unexpected HTTP status: '
                         '503 Service Unavailable' } ],
            [ { 'status': 'Pull complete' } ] )
        self.assertIsNone( failure )
        self.assertEqual( ( requested, waits ), ( 3, [ 10, 30 ] ) )
        self.assertEqual( len( lines ), 2, lines )
        for line, reason, wait in zip( lines, ( '429', '503' ),
                                       ( '10 s', '30 s' ) ):
            self.assertEqual( line.count( '\n' ), 1, line )
            for text in 'cn:1', reason, wait:
                self.assertIn( text, line )

    def testPullRefusedAlways( self ):
        "The third refusal ends the pull with its error"
        failure, requested, waits, _lines = self.pull(
            ( 500, REFUSED ), ( 500, REFUSED ), ( 500, 'last: ' + REFUSED ) )
        self.assertIn( 'last: ', str( failure ) )
        self.assertEqual( ( requested, waits ), ( 3, [ 10, 30 ] ) )

    def testPullLayer( self ):
        "The status of a refused layer is in its progress line, not in the text"
        for code, tries in ( 429, 2 ), ( 403, 1 ):
            failure, requested, _waits, _lines = self.pull(
                [ { 'status': 'Pulling from library/cn' },
                  { 'error': LIMIT, 'errorDetail': { 'code': code, 'message': LIMIT } } ],
                [ { 'status': 'Pull complete' } ] )
            self.assertEqual( str( failure ), 'None' if tries == 2 else LIMIT )
            self.assertEqual( requested, tries )
        self.assertEqual( str( self.pull( [ { 'error': LIMIT, 'errorDetail': None } ] )[ 0 ] ), LIMIT )

    def testPullSlow( self ):
        "Podman repeats a request itself: a refusal after 123 s is the last one"
        for took, tries in ( 33, 3 ), ( 123, 1 ):
            failure, requested, _waits, _lines = self.pull(
                *[ ( 500, REFUSED ) ] * 3, took=took )
            self.assertIn( '429', str( failure ) )
            self.assertEqual( requested, tries )

    def testPullTemporary( self ):
        "Which errors of Docker and Podman get a second try, and which none"
        for again, status, text in (
                ( True, 429, 'too many requests' ),
                ( True, 500, 'toomanyrequests: You have reached your pull '
                             'rate limit' ),
                ( True, 500, 'too many requests to registry' ),
                ( True, 500, 'error parsing HTTP 429 response body: invalid '
                             "character 'T'" ),
                ( True, 500, 'received unexpected HTTP status: '
                             '502 Bad Gateway' ),
                ( True, 500, 'net/http: TLS handshake timeout' ),
                ( True, 500, 'dial tcp 192.0.2.1:443: i/o timeout' ),
                ( True, 500, 'dial tcp 192.0.2.1:443: connect: connection '
                             'timed out' ),
                ( True, 500, 'read: connection reset by peer' ),
                ( True, 500, 'net/http: request canceled (Client.Timeout '
                             'exceeded while awaiting headers)' ),
                ( True, 500, 'context deadline exceeded' ),
                ( True, 500, 'unexpected EOF' ),
                ( True, 500, 'EOF' ),
                ( True, 500, 'Head "https://192.0.2.1/v2/cn/manifests/1": EOF' ),
                ( True, 500, 'http: server closed idle connection' ),
                ( True, 500, 'write tcp 192.0.2.2:40000->192.0.2.1:443: '
                             'write: broken pipe' ),
                ( False, 400, 'invalid reference format' ),
                ( False, 403, REFUSED ),
                ( False, 404, 'pull access denied for cn, repository does '
                              'not exist' ),
                ( False, 500, 'error from registry: denied\ndenied' ),
                ( False, 500, 'dial tcp 127.0.0.1:5000: connect: '
                              'connection refused' ),
                ( False, 500, 'dial tcp: lookup registry.example: '
                              'no such host' ),
                ( False, 500, 'dial tcp 192.0.2.1:443: connect: '
                              'no route to host' ),
                ( False, 500, 'write |1: broken pipe' ),
                ( False, 500, 'no space left on device' ) ):
            with self.subTest( status=status, text=text ):
                failure, requested, waits, lines = self.pull(
                    ( status, text ), [ { 'status': 'Pull complete' } ] )
                if again:
                    self.assertIsNone( failure )
                    self.assertEqual( requested, 2 )
                else:
                    self.assertIn( text, str( failure ) )
                    self.assertEqual( ( requested, waits, lines ),
                                      ( 1, [], [] ) )

    def testPullNames( self ):
        "The name of an image does not make an error temporary or permanent"
        for image in ( 'localhost:5000/timeout-test:1', 'timeout', 'cn:timeout',
                       'eof', 'cn:EOF', 'toomanyrequests', 'cn:429' ):
            name, _sep, tag = image.rpartition( ':' )
            for again, text in (
                    ( False, 'failed to resolve reference "docker.io/library/'
                             '%s": connect: connection refused' % image ),
                    ( False, 'initializing source docker://%s: reading '
                             'manifest %s in %s: connect: connection refused'
                             % ( image, tag, name ) ),
                    ( True, 'initializing source docker://%s: dial tcp '
                            '192.0.2.1:443: i/o timeout' % image ) ):
                with self.subTest( image=image, text=text ):
                    _failure, requested, _waits, _lines = self.pull(
                        ( 500, text ), [ { 'status': 'Pull complete' } ],
                        image=image )
                    self.assertEqual( requested, 2 if again else 1 )

    def testCpus( self ):
        "cpus= takes a fraction of a CPU"
        net = Containernet( controller=None )
        try:
            d1 = net.addDocker( 'd1', dimage=IMAGE, cpus=.29 )
            host = d1.dcli.inspect_container( d1.dc )[ 'HostConfig' ]
            self.assertEqual( host[ 'NanoCpus' ], 290000000 )
        finally:
            net.stop()

    def testRetryContainerStop( self ):
        "A failed removal keeps the lab id until the next stop"
        net = Containernet( controller=None, lab='ab' )
        host = net.addDocker( 'd1', dimage=IMAGE )
        try:
            with mock.patch.object( host.dcli, 'remove_container',
                                    side_effect=docker.errors.APIError( 'busy' ) ):
                with self.assertRaisesRegex( RuntimeError, 'd1' ):
                    net.stop()
                self.assertGreaterEqual( net.labLock.fileno(), 0 )
        finally:
            net.stop()
        with self.assertRaises( docker.errors.NotFound ):
            host.dcli.inspect_container( host.dc )

    def testNoUpdateWithoutLimits( self ):
        "A host without limits gets no update call and no cgroup parent"
        net = Containernet( controller=None )
        try:
            with mock.patch.object( docker.APIClient,
                                    'update_container' ) as update:
                d1 = net.addDocker( 'd1', dimage=IMAGE )
            self.assertEqual( update.call_args_list, [] )
            hc = d1.dcli.inspect_container( d1.dc )[ 'HostConfig' ]
            self.assertEqual( hc[ 'CgroupParent' ], '' )
        finally:
            net.stop()

    def testOneClientForAllHosts( self ):
        "The hosts share one client, so the engine gets one version request"
        net = Containernet( controller=None )
        version = docker.APIClient._retrieve_server_version
        try:
            with mock.patch.object( docker.APIClient,
                                    '_retrieve_server_version',
                                    autospec=True,
                                    side_effect=version ) as call:
                net.addDocker( 'd1', dimage=IMAGE )
                net.addDocker( 'd2', dimage=IMAGE )
            self.assertLess( call.call_count, 2 )
        finally:
            net.stop()

    def testNoPublishedPorts( self ):
        "An exposed port of a host gets no host port by default"
        net = Containernet( controller=None )
        try:
            d1 = net.addDocker( 'd1', dimage=IMAGE, ports=[ 8080 ] )
            self.assertFalse( d1.dcli.port( d1.dc, 8080 ) )
        finally:
            net.stop()

    def testExtraHosts( self ):
        "extra_hosts reaches /etc/hosts, also without a Docker network"
        net = Containernet( controller=None )
        try:
            for i, mode in enumerate( ( None, 'none' ) ):
                with self.subTest( network_mode=mode ):
                    d = net.addDocker( 'd%d' % i, dimage=IMAGE,
                                       network_mode=mode, extra_hosts={
                                           'server.lab': '10.0.0.2' } )
                    self.assertEqual(
                        d.cmd( 'getent hosts server.lab' ).split(),
                        [ '10.0.0.2', 'server.lab' ] )
        finally:
            net.stop()

    def testCgroupns( self ):
        "cgroupns gives the container the cgroup namespace of its choice"
        net = Containernet( controller=None )
        try:
            for mode in ( 'private', 'host' ):
                with self.subTest( cgroupns=mode ):
                    d = net.addDocker( 'd' + mode, dimage=IMAGE,
                                       cgroupns=mode )
                    hc = d.dcli.inspect_container( d.dc )[ 'HostConfig' ]
                    self.assertEqual( hc[ 'CgroupnsMode' ], mode )
                    # A private namespace has its cgroup as the root
                    own = d.cmd( 'cat /proc/self/cgroup' ).strip()
                    self.assertEqual( own == '0::/', mode == 'private',
                                      own )
        finally:
            net.stop()

    def testSecurityOpt( self ):
        "security_opt reaches the host config and the container"
        net = Containernet( controller=None )
        try:
            opts = [ 'apparmor=unconfined', 'no-new-privileges' ]
            d = net.addDocker( 'd1', dimage=IMAGE, security_opt=opts )
            hc = d.dcli.inspect_container( d.dc )[ 'HostConfig' ]
            # Docker keeps the order of the options, Podman reports them
            # in an order of its own
            self.assertCountEqual( hc[ 'SecurityOpt' ], opts )
            self.assertEqual(
                d.cmd( 'grep NoNewPrivs /proc/1/status' ).split(),
                [ 'NoNewPrivs:', '1' ] )
            # Where AppArmor runs, no profile confines the main process of
            # the container: "unconfined", or a stack in the mode
            # unconfined, such as "crun//&unconfined (unconfined)"
            if os.path.isdir( '/sys/kernel/security/apparmor' ):
                label = d.cmd( 'cat /proc/1/attr/apparmor/current' ).strip()
                self.assertTrue( label == 'unconfined' or
                                 label.endswith( '(unconfined)' ), label )
        finally:
            net.stop()

    def testCapAddNoDuplicates( self ):
        """cap_add keeps the entries of the caller and adds net_admin and
           net_raw only if no entry names them, in any case, with or
           without CAP_"""
        net = Containernet( controller=None )
        try:
            for i, caps in enumerate( ( [ 'NET_ADMIN', 'NET_RAW' ],
                                        [ 'CAP_NET_ADMIN', 'cap_net_raw' ],
                                        [ 'sys_admin' ] ) ):
                with self.subTest( cap_add=caps ):
                    d = net.addDocker( 'd%d' % i, dimage=IMAGE,
                                       cap_add=caps )
                    got = d.dcli.inspect_container(
                        d.dc )[ 'HostConfig' ][ 'CapAdd' ]
                    names = [ c.upper().removeprefix( 'CAP_' )
                              for c in got ]
                    self.assertEqual( len( names ), len( set( names ) ),
                                      got )
                    self.assertLessEqual( { 'NET_ADMIN', 'NET_RAW' },
                                          set( names ), got )
                    self.assertEqual( d.cap_add[ :len( caps ) ], caps )
        finally:
            net.stop()

    def testRmOwnership( self ):
        "An invalid name and a foreign container both survive rm=True"
        net = Containernet( controller=None )
        other = Containernet( controller=None, lab='ab' )
        try:
            host = other.addDocker( 'd1', dimage=IMAGE )
            with self.assertRaisesRegex( Exception, 'node name' ):
                net.addDocker( 'ab.d1', dimage=IMAGE, rm=True )
            state = host.dcli.inspect_container( host.dc )[ 'State' ]
            self.assertTrue( state[ 'Running' ] )
            old = host.dcli.create_container( IMAGE, name='mn.foreign' )
            self.addCleanup( host.dcli.remove_container, old, force=True )
            with self.assertRaisesRegex( Exception, 'mn.foreign' ):
                net.addDocker( 'foreign', dimage=IMAGE, rm=True )
            kept = host.dcli.inspect_container( 'mn.foreign' )
            self.assertEqual( kept[ 'Id' ], old[ 'Id' ] )
        finally:
            net.stop()
            other.stop()

    def testRmExactName( self ):
        """rm=True removes only the container mn.<name>, not a container
           whose name starts with it"""
        net = Containernet( controller=None )
        try:
            hosts = [ net.addDocker( 'app01', dimage=IMAGE ),
                      net.addDocker( 'app', dimage=IMAGE, rm=True ) ]
            # An old mn.web, as a lab without a stop leaves it
            cli = hosts[ 0 ].dcli
            old = cli.create_container(
                IMAGE, name='mn.web', labels=[ 'com.containernet' ], volumes=[ '/data' ] )
            cli.start( old )
            volume = cli.inspect_container( old )[ 'Mounts' ][ 0 ][ 'Name' ]
            hosts += [ net.addDocker( 'web01', dimage=IMAGE ),
                       net.addDocker( 'web', dimage=IMAGE, rm=True ) ]
            self.assertNotEqual( hosts[ -1 ].did, old[ 'Id' ] )
            self.assertNotIn( volume, [ v[ 'Name' ] for v in cli.volumes()[ 'Volumes' ] or [] ] )
            for d in hosts:
                state = d.dcli.inspect_container( d.dc )[ 'State' ]
                self.assertTrue( state[ 'Running' ], d.name )
        finally:
            net.stop()

    def testCleanupRemovesVolumes( self ):
        "mn -c removes the anonymous volumes of a container, as stop() does"
        cli = docker.from_env().api

        def volumes():
            return { v[ 'Name' ] for v in cli.volumes()[ 'Volumes' ] or [] }

        before = volumes()
        net = Containernet( controller=None )
        # A path without a host part: an anonymous volume
        net.addDocker( 'd1', dimage=IMAGE, volumes=[ '/data' ] )
        self.assertEqual( len( volumes() - before ), 1 )
        cleanup()
        self.assertEqual( volumes() - before, set() )

    def testStopSignal( self ):
        """stop_signal reaches the main process of the container, and
           stop_timeout gives it the time to react before the kill"""
        out = tempfile.mkdtemp()
        # bash as PID 1 ignores each signal without a trap. The trap
        # takes 2 seconds, so a kill at once leaves no marker.
        main = ( "trap 'sleep 2; touch /out/stopped; exit' SIGRTMIN+3; "
                 "while :; do sleep 1 & wait; done" )
        try:
            net = Containernet( controller=None )
            try:
                d = net.addDocker( 'd1', dimage=IMAGE,
                                   dcmd=[ 'bash', '-c', main ],
                                   # z: SELinux lets the container write
                                   volumes=[ out + ':/out:z' ],
                                   stop_signal='SIGRTMIN+3',
                                   stop_timeout=20 )
                config = d.dcli.inspect_container( d.dc )[ 'Config' ]
                # Docker reports the name of the signal, Podman its number
                self.assertIn( config.get( 'StopSignal' ),
                               ( 'SIGRTMIN+3', str( signal.SIGRTMIN + 3 ) ) )
            finally:
                net.stop()
            self.assertTrue( os.path.exists( os.path.join( out, 'stopped' ) ) )
        finally:
            shutil.rmtree( out )

    def testImageCmd( self ):
        """The shell splits the command of imageCmd() into the argument
           list of Docker: ENTRYPOINT + CMD, each in exec or shell form"""
        tail = ' > /dev/pts/0 2>&1 &'
        exe = [ 'nginx', '-g', 'daemon off;' ]
        shell = [ '/bin/sh', '-c', "nginx -g 'daemon off;'" ]
        entry = [ '/entry.sh', 'a b' ]
        for ep, cmd in ( ( None, exe ), ( None, shell ),
                         ( entry, exe ), ( entry, shell ),
                         ( entry, None ) ):
            with self.subTest( entrypoint=ep, cmd=cmd ):
                line = Docker.imageCmd( ep, cmd )
                self.assertTrue( line.endswith( tail ), line )
                self.assertEqual( shlex.split( line[ :-len( tail ) ] ),
                                  ( ep or [] ) + ( cmd or [] ) )
        self.assertIsNone( Docker.imageCmd( None, None ) )

    def testInspectInterrupt( self ):
        "Ctrl-C ends the inspection of the image"
        d = Docker.__new__( Docker )
        d.dcli = mock.Mock()
        d.dcli.inspect_image.side_effect = KeyboardInterrupt
        for field in d.get_cmd_field, d.get_entrypoint_field:
            self.assertRaises( KeyboardInterrupt, field, IMAGE )

    def testStartCmdWithQuotes( self ):
        """start() keeps the space and the quotes of an argument of CMD or
           ENTRYPOINT, and an image with only one of them is no error"""
        for dockerfile in CMDFILE, ENTRYFILE:
            with self.subTest( dockerfile=dockerfile ):
                self.assertEqual( self.startImage( dockerfile ), 'daemon off;' )

    def startImage( self, dockerfile ):
        "Return what the command of the image wrote after start()"
        client = docker.from_env()
        client.images.build( fileobj=io.BytesIO( dockerfile ), tag=CMDIMAGE,
                             rm=True )
        net = Containernet( controller=None )
        try:
            d1 = net.addDocker( 'd1', dimage=CMDIMAGE )
            with self.assertNoLogs( 'mininet', level='ERROR' ):
                d1.start()
            out = ''
            for _ in range( 50 ):
                out = d1.cmd( 'cat /tmp/cmd.out 2>/dev/null' ).strip()
                if out:
                    break
                time.sleep( .1 )
        finally:
            net.stop()
            client.images.remove( CMDIMAGE, force=True )
        return out


if __name__ == '__main__':
    unittest.main()
