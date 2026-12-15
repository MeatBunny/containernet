"""Cloud Hypervisor guests and NoCloud disks for Containernet."""

import fcntl
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
from time import monotonic, sleep
import uuid

from mininet.node import Node
from mininet.link import TCIntf


def _diskType( path ):
    "Recognize a standalone qcow2 image, or a sector-aligned raw disk."
    with open( path, 'rb' ) as stream:
        header = stream.read( 104 )
        size = os.fstat( stream.fileno() ).st_size
    if header.startswith( b'QFI\xfb' ):
        if len( header ) < 72 or int.from_bytes( header[ 4:8 ], 'big' ) not in ( 2, 3 ):
            raise ValueError( 'Invalid qcow2 header' )
        if any( header[ 8:20 ] ):
            raise ValueError( 'A qcow2 backing file is not supported' )
        return 'qcow2'
    if size < 512 or size % 512:
        raise ValueError( 'Expected a raw or qcow2 disk' )
    return 'raw'


def _file( path ):
    path = Path( path ).resolve( strict=True )
    if not stat.S_ISREG( path.stat().st_mode ) or ',' in str( path ):
        raise ValueError( 'Expected a regular file with no comma in its path' )
    return path


class Disk:
    "Hold a shared lock during copy or an exclusive lock throughout persistent use."

    def __init__( self, image, directory, persistent=False, timeout=120 ):
        image = _file( image )
        self.path = image if persistent else directory / 'guest.img'
        self.lock = image.open( 'r+b' if persistent else 'rb' )
        try:
            mode = fcntl.LOCK_EX if persistent else fcntl.LOCK_SH
            fcntl.flock( self.lock, mode | fcntl.LOCK_NB )
            self.kind = _diskType( image )
            if not persistent:
                subprocess.run( [ 'cp', '--reflink=auto', '--sparse=always', '--',
                                  image, self.path ], check=True, timeout=timeout )
                self.lock.close()
        except BaseException:
            self.lock.close()
            if not persistent:
                self.path.unlink( missing_ok=True )
            raise

    def close( self ):
        self.lock.close()


def _longName( name, alias ):
    "VFAT entries precede the 8.3 name, last group of 13 characters first."
    checksum = 0
    for byte in alias:
        checksum = ( ( checksum >> 1 ) + ( ( checksum & 1 ) << 7 ) + byte ) & 255
    raw = name.encode( 'utf-16-le' ) + b'\0\0'
    count = ( len( raw ) + 25 ) // 26
    for index in reversed( range( count ) ):
        part = raw[ 26 * index:26 * ( index + 1 ) ].ljust( 26, b'\xff' )
        order = index + 1 | ( 0x40 if index == count - 1 else 0 )
        yield struct.pack( '<B10sBBBx12sxx4s', order, part[ :10 ], 15, 0, checksum,
                           part[ 10:22 ], part[ 22: ] )


def _fat( path, files ):
    """A 1.44 MiB FAT12 volume. One reserved sector, two nine-sector
       FATs, 224 root entries and one sector per data cluster."""
    image = bytearray( 2880 * 512 )
    label = b'cidata     '
    struct.pack_into( '<3s8sHBHBHHBHHHII3BI11s8s', image, 0,
                      b'\xeb\x3c\x90', b'MSDOS5.0', 512, 1, 1, 2, 224, 2880,
                      0xf0, 9, 18, 2, 0, 0, 0, 0, 0x29, 1, label, b'FAT12   ' )
    image[ 510:512 ] = b'\x55\xaa'
    root = bytearray( struct.pack( '<11sB20x', label, 8 ) )
    fat = bytearray( 9 * 512 )
    fat[ :3 ] = b'\xf0\xff\xff'
    cluster = 2
    for number, ( name, data ) in enumerate( files.items(), 1 ):
        alias = ( 'FILE%04dDAT' % number ).encode()
        for entry in _longName( name, alias ):
            root.extend( entry )
        root.extend( struct.pack( '<11sB14xHI', alias, 32, cluster, len( data ) ) )
        offset = ( 33 + cluster - 2 ) * 512
        if not data or offset + len( data ) > len( image ) or len( root ) > 224 * 32:
            raise ValueError( 'Invalid NoCloud seed size' )
        image[ offset:offset + len( data ) ] = data
        end = cluster + ( len( data ) + 511 ) // 512
        while cluster < end:
            value = cluster + 1 if cluster + 1 < end else 0xfff
            pos = cluster * 3 // 2
            value <<= 4 * ( cluster % 2 )
            fat[ pos ] |= value & 255
            fat[ pos + 1 ] |= value >> 8
            cluster += 1
    image[ 512:10 * 512 ] = image[ 10 * 512:19 * 512 ] = fat
    image[ 19 * 512:19 * 512 + len( root ) ] = root
    path.write_bytes( image )


def seedFiles( hostname, interfaces, username=None, sshKeys=() ):
    "Build JSON (a YAML subset) for NoCloud, with addresses matched by MAC."
    meta = { 'instance-id': str( uuid.uuid4() ), 'local-hostname': hostname }
    user = { 'hostname': hostname }
    if username:
        user[ 'user' ] = { 'name': username }
    if sshKeys:
        user[ 'ssh_authorized_keys' ] = [ sshKeys ] if isinstance( sshKeys, str ) else list( sshKeys )
    ethernets = {}
    for nic in interfaces:
        config = { 'match': { 'macaddress': nic[ 'mac' ] }, 'mtu': nic[ 'mtu' ] }
        if nic.get( 'ip' ):
            config[ 'addresses' ] = [ str( ipaddress.ip_interface( nic[ 'ip' ] ) ) ]
        else:
            config[ 'dhcp4' ] = True
            config[ 'optional' ] = True
        ethernets[ nic[ 'id' ] ] = config
    return { 'meta-data': json.dumps( meta ).encode(),
             'user-data': b'#cloud-config\n' + json.dumps( user ).encode(),
             'network-config': json.dumps( dict( version=2, ethernets=ethernets ) ).encode() }


def _remaining( deadline ):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError( 'VM deadline expired' )
    return seconds


def _timeout( seconds ):
    if not isinstance( seconds, ( int, float ) ) or not math.isfinite( seconds ) or seconds <= 0:
        raise ValueError( 'Expected a positive finite timeout' )
    return seconds


def _connect( path, timeout ):
    sock = socket.socket( socket.AF_UNIX )
    try:
        sock.settimeout( timeout )
        sock.connect( str( path ) )
        return sock
    except BaseException:
        sock.close()
        raise


class VMIntf( TCIntf ):
    "Keep the guest address in the topology and off the namespace veth."

    def setIP( self, ipstr, prefixLen=8, overwrite=True ):
        address = ipstr if '/' in ipstr else '%s/%s' % ( ipstr, prefixLen )
        interface = ipaddress.ip_interface( address )
        self.ip = str( interface.ip )
        self.prefixLen = interface.network.prefixlen
        return ''

    def updateIP( self ):
        return self.ip

    def updateAddr( self ):
        return self.ip, self.mac


class CloudHypervisor( Node ):
    """A KVM guest. The private shell holds the namespaces, while the
       guest and the host side of the link use separate command paths."""

    def __init__( self, name, image, cpus=2, memory=1024, persistent=False,
                  firmware='/usr/local/share/cloud-hypervisor/CLOUDHV.fd',
                  executable='/usr/local/bin/cloud-hypervisor', seed=True,
                  username=None, sshKeys=(), bootTimeout=120, windows=False,
                  inNamespace=True, privatePids=True, **params ):
        if not inNamespace or not privatePids or params.get( 'privateDirs' ):
            raise ValueError( 'VMs need isolated namespaces and no privateDirs' )
        if type( cpus ) is not int or not 1 <= cpus <= 255:
            raise ValueError( 'cpus must be an integer from 1 to 255' )
        if type( memory ) is not int or memory <= 0:
            raise ValueError( 'memory must be a positive integer in MiB' )
        self.bootTimeout = _timeout( bootTimeout )
        self.cpus, self.memory = cpus, memory
        self.image, self.persistent = _file( image ), persistent
        self.executable, self.firmware = _file( executable ), _file( firmware )
        self.seed = seed if seed in ( True, False, None ) else _file( seed )
        self.username, self.sshKeys, self.windows = username, sshKeys, windows
        self.directory = self.process = self.disk = None
        self.apiSocket = self.serialSocket = self.vsockSocket = None
        self.taps = {}
        self.state = 'created'
        super().__init__( name, inNamespace=True, privatePids=True, **params )

    def _setupShell( self ):
        "The namespace holder never accepts commands on its terminal."

    def netPexec( self, cmd, timeout=10 ):
        "Run an argument vector inside the node namespaces."
        process = Node.popen( self, cmd, stdin=subprocess.DEVNULL, text=True )
        try:
            out, err = process.communicate( timeout=timeout )
        except BaseException:
            process.kill()
            process.wait()
            raise
        return out, err, process.returncode

    def netCmd( self, *args, **kwargs ):
        cmd = ' '.join( str( arg ) for arg in args )
        out, err, _code = self.netPexec( [ 'sh', '-c', cmd ], **kwargs )
        return out + err

    def popen( self, *args, **kwargs ):
        raise NotImplementedError( 'Guest popen is unavailable' )

    def cmd( self, *args, **kwargs ):
        raise RuntimeError( 'Guest commands unavailable' )

    sendCmd = pexec = cmd

    def _api( self, operation, body=None, timeout=3 ):
        client = http.client.HTTPConnection( 'localhost' )
        try:
            client.sock = _connect( self.apiSocket, timeout )
            client.request( 'GET' if operation == 'info' else 'PUT',
                            '/api/v1/vm.' + operation,
                            None if body is None else json.dumps( body ),
                            { 'Content-Type': 'application/json' } )
            response = client.getresponse()
            data = response.read()
            if not 200 <= response.status < 300:
                raise RuntimeError( '%s: %s' % ( operation, data.decode( errors='replace' ) ) )
            return json.loads( data ) if data else {}
        finally:
            client.close()

    def _checkProcess( self ):
        if self.process is None:
            raise RuntimeError( 'VM is not running' )
        if self.process.poll() is not None:
            self.state = 'exited'
            log = ( self.directory / 'log' ).read_text( errors='replace' )
            raise RuntimeError( 'Cloud Hypervisor exited (%s): %s' %
                                ( self.process.returncode, log[ -1500: ] ) )

    def _wait( self, ready, deadline, description ):
        reason = ''
        while monotonic() < deadline:
            self._checkProcess()
            try:
                if ready( min( 2, _remaining( deadline ) ) ):
                    return
            except ( OSError, http.client.HTTPException ) as exc:
                reason = str( exc )
            sleep( min( .1, max( 0, deadline - monotonic() ) ) )
        raise TimeoutError( '%s timed out waiting for %s. %s' % ( self.name, description, reason ) )

    def config( self, **params ):
        "Guest addresses are set in the seed. Only bring up loopback here."
        self._net( 'ip', 'link', 'set', 'lo', 'up' )
        return {}

    def _net( self, *cmd ):
        out, err, code = self.netPexec( list( cmd ) )
        if code:
            raise RuntimeError( '%s: %s' % ( ' '.join( cmd ), err ) )
        return out

    def _tap( self, intf ):
        port = self.ports[ intf ]
        tap = 'tap%d' % port
        dev = intf.name
        if 'mtu' in intf.params:
            self._net( 'ip', 'link', 'set', dev, 'mtu', str( intf.params[ 'mtu' ] ) )
        mtu = json.loads( self._net( 'ip', '-j', 'link', 'show', dev ) )[ 0 ][ 'mtu' ]
        self._net( 'ip', 'tuntap', 'add', tap, 'mode', 'tap' )
        self.taps[ intf ] = tap
        self._net( 'ip', 'link', 'set', tap, 'mtu', str( mtu ), 'up' )
        for src, dst in ( ( dev, tap ), ( tap, dev ) ):
            self._net( 'tc', 'qdisc', 'add', 'dev', src, 'clsact' )
            self._net( 'tc', 'filter', 'add', 'dev', src, 'ingress', 'matchall',
                       'action', 'mirred', 'egress', 'redirect', 'dev', dst )
        return dict( id='nic%d' % port, tap=tap, mac=intf.mac, mtu=mtu )

    def _interfaces( self ):
        nics = []
        for intf in self.intfList():
            nic = self._tap( intf )
            if intf.ip:
                nic[ 'ip' ] = '%s/%s' % ( intf.ip, intf.prefixLen )
            nics.append( nic )
        return nics

    def _command( self, deadline ):
        directory = self.directory
        self.apiSocket = directory / 'api'
        self.serialSocket = directory / 'serial'
        self.vsockSocket = directory / 'vsock'
        self.disk = Disk( self.image, directory, self.persistent, _remaining( deadline ) )
        nics = self._interfaces()
        cpu = 'boot=%d' % self.cpus + ( ',kvm_hyperv=on' if self.windows else '' )
        cmd = [ str( self.executable ), '--api-socket', 'path=' + str( self.apiSocket ),
                '--firmware', str( self.firmware ), '--cpus', cpu,
                '--memory', 'size=%dM' % self.memory, '--console', 'off',
                '--serial', 'socket=' + str( self.serialSocket ),
                '--vsock', 'cid=3,socket=' + str( self.vsockSocket ),
                '--disk', 'path=%s,image_type=%s' % ( self.disk.path, self.disk.kind ) ]
        seed = self.seed
        if seed is True:
            seed = directory / 'seed.img'
            _fat( seed, seedFiles( self.name, nics, self.username, self.sshKeys ) )
        if seed:
            cmd.append( 'path=%s,image_type=raw,readonly=on' % seed )
        if nics:
            cmd.append( '--net' )
            cmd.extend( 'tap={tap},mac={mac},id={id},mtu={mtu}'.format( **nic ) for nic in nics )
        return cmd

    def start( self ):
        "Apply one deadline to disk preparation, VMM startup and guest readiness."
        if self.process:
            self._checkProcess()
            return
        deadline = monotonic() + self.bootTimeout
        if not os.access( self.executable, os.X_OK ) or not os.access( self.firmware, os.R_OK ):
            raise PermissionError( 'Check Cloud Hypervisor and firmware permissions' )
        if not os.access( '/dev/kvm', os.R_OK | os.W_OK ) or not Path( '/dev/kvm' ).is_char_device():
            raise RuntimeError( 'VM nodes need /dev/kvm and nested KVM in a VM' )
        self.directory = Path( tempfile.mkdtemp( prefix='cn-vm-', dir='/var/tmp' ) )
        try:
            self.state = 'starting'
            cmd = self._command( deadline )
            with ( self.directory / 'log' ).open( 'wb' ) as log:
                self.process = Node.popen( self, cmd, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=log )
            self._wait( lambda t: self._api( 'info', timeout=t )[ 'state' ] == 'Running',
                        deadline, 'guest boot' )
            self.state = 'booted'
            self._ready( deadline )
        except BaseException:
            self.shutdown( graceful=False )
            raise

    def _ready( self, deadline ):
        "Optional guest readiness probe."

    def shutdown( self, graceful=True ):
        "Release disks only after the namespace-aware launcher exits."
        process = self.process
        if process and process.poll() is None:
            if graceful:
                try:
                    self._api( 'power-button', timeout=2 )
                    process.wait( timeout=8 )
                except ( OSError, RuntimeError, http.client.HTTPException, subprocess.TimeoutExpired ):
                    pass
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait( timeout=2 )
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait( timeout=3 )
        self.process = None
        if self.disk:
            self.disk.close()
            self.disk = None
        if self.directory:
            shutil.rmtree( self.directory )
            self.directory = None
        self.state = 'stopped'

    def terminate( self ):
        self.shutdown()
        super().terminate()
