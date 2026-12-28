"""QEMU/KVM and Cloud Hypervisor guests and NoCloud disks for Containernet."""

import base64
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import contextmanager, suppress
import fcntl
import hashlib
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import select
import shlex
import shutil
import socket
import stat
import struct
import subprocess
from tempfile import NamedTemporaryFile
import threading
from time import monotonic, monotonic_ns, sleep
import uuid

from mininet.teardown import attempt, raiseFailures
from mininet.log import error, warn
from mininet.node import Node
from mininet.link import TCIntf


# Not below /var/tmp: any user can take the name there, and systemd removes old sockets.
_VM_ROOT = Path( '/var/lib/containernet/vms' )
_OLD_VM_ROOT = Path( '/var/tmp/containernet-vms' )  # of earlier versions, only for the cleanup


def _private( path ):
    attrs = path.lstat()
    return attrs.st_uid == 0 and attrs.st_mode == stat.S_IFDIR | 0o700


def _ownedVMs():
    "Only accept our exact marker in a root-only directory with no symlinks."
    paths = [ path for root in ( _VM_ROOT, _OLD_VM_ROOT )
              if root.exists() and _private( root ) for path in root.iterdir() ]
    for path in paths:
        if not re.fullmatch( r'vm-[0-9a-f]{32}', path.name ):
            continue
        try:
            marker = path / 'owner'
            if not _private( path ) or not stat.S_ISREG( marker.lstat().st_mode ):
                continue
            match = re.fullmatch( 'containernet-vm ' + path.name + ' ([a-z0-9]{2}|)',
                                  marker.read_text( errors='replace' ) )
            if match:
                yield path, match.group( 1 )
        except FileNotFoundError:
            continue


def vmLabs():
    return { lab for _, lab in _ownedVMs() }


def cleanVMs( lab ):
    """Killing the node's PID 1 ends the guest. The launcher holds the
       marker locked until exit. Never look for processes by binary name."""
    errors = []
    for path, owner in _ownedVMs():
        if owner == lab:
            attempt( errors, _cleanVM, path )
    raiseFailures( errors )


def _cleanVM( path ):
    with suppress( FileNotFoundError ), ( path / 'owner' ).open() as lock:
        deadline = monotonic() + 3
        while True:
            try:
                fcntl.flock( lock, fcntl.LOCK_EX | fcntl.LOCK_NB )
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise RuntimeError( 'VM still running: %s' % path ) from None
                sleep( .05 )
    _removeWorkspace( path )


def _removeWorkspace( path ):
    "Keep the ownership marker until everything else is gone."
    marker = path / 'owner'
    try:
        for child in path.iterdir():
            if child == marker:
                continue
            if not child.is_symlink() and child.is_dir():
                shutil.rmtree( child )
            else:
                child.unlink( missing_ok=True )
        mark = marker.read_text() if marker.exists() else None
        marker.unlink( missing_ok=True )
        try:
            path.rmdir()
        except OSError:
            if mark and path.exists():
                with marker.open( 'x' ) as file:
                    file.write( mark )
            raise
    except FileNotFoundError:
        if path.exists():
            raise


def _diskType( stream ):
    "Recognize a standalone qcow2 image, or a sector-aligned raw disk."
    header = stream.read( 104 )
    if header.startswith( b'QFI\xfb' ):
        version = int.from_bytes( header[ 4:8 ], 'big' )
        if version not in ( 2, 3 ) or len( header ) < ( 72 if version == 2 else 104 ):
            raise ValueError( 'Invalid qcow2 header' )
        if any( header[ 8:20 ] ):
            raise ValueError( 'A qcow2 backing file is not supported' )
        if version == 3 and int.from_bytes( header[ 72:80 ], 'big' ) & 4:
            raise ValueError( 'A qcow2 external data file is not supported' )
        return 'qcow2'
    size = stream.seek( 0, os.SEEK_END )  # also of a block device
    if size < 512 or size % 512:
        raise ValueError( 'Expected a raw or qcow2 disk' )
    return 'raw'


def _file( path ):
    path = Path( path ).resolve( strict=True )
    if ',' in str( path ):
        raise ValueError( 'VM file paths cannot contain commas: %s' % path )
    return path


class Disk:
    "Lock the base while in use. A completed reflink is independent."

    def __init__( self, image, directory, persistent=False, timeout=120, prefix=(), reflink=False, size=None ):
        self.checkMode( persistent, reflink, size )
        image = _file( image )
        self.path = image if persistent else directory / 'guest.img'
        self.overlay = not persistent and not reflink
        self.lock = image.open( 'r+b' if persistent else 'rb' )
        created = False
        try:
            mode = fcntl.LOCK_EX if persistent else fcntl.LOCK_SH
            fcntl.flock( self.lock, mode | fcntl.LOCK_NB )
            self.kind = _diskType( self.lock )
            if not persistent:
                self.path.touch( mode=0o600, exist_ok=False )
                created = True
                if reflink:
                    cmd = [ 'cp', '--reflink=always', '--', image, self.path ]
                else:
                    cmd = [ 'qemu-img', 'create', '-q', '-f', 'qcow2', '-F', self.kind,
                            '-b', image, self.path ]
                    if size is not None:
                        cmd.append( str( size ) )
                    self.kind = 'qcow2'
                subprocess.run( [ *prefix, *cmd ], check=True, timeout=timeout )
                if reflink:
                    self.lock.close()
        except BaseException:
            self.lock.close()
            if created:
                self.path.unlink( missing_ok=True )
            raise

    @staticmethod
    def checkMode( persistent, reflink, size=None ):
        if type( persistent ) is not bool or type( reflink ) is not bool:
            raise ValueError( 'persistent and reflink must be True or False' )
        if persistent and reflink:
            raise ValueError( 'Choose either persistent=True or reflink=True' )
        if size is not None and ( persistent or reflink ):
            raise ValueError( 'diskSize needs the overlay, without persistent=True and reflink=True' )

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
        yield struct.pack( '<B10sBBB12sxx4s', order, part[ :10 ], 15, 0, checksum,
                           part[ 10:22 ], part[ 22: ] )


def writeFatDisk( path, files ):
    """Create a private, caller-owned 1.44 MB FAT12 disk labelled cidata.
       Map simple ASCII filenames (up to 64 characters) to nonempty bytes.
       The destination must not exist. No directories or short alias names."""
    if not isinstance( files, Mapping ) or not files:
        raise ValueError( 'Expected a nonempty mapping of filenames to bytes' )
    names = { 'CIDATA' }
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
        if not isinstance( name, str ) or not re.fullmatch( r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', name ):
            raise ValueError( 'Invalid FAT filename' )
        upper = name.upper()
        if ( name.endswith( '.' ) or upper in names or re.fullmatch( r'FILE[0-9]{4}\.DAT', upper )
                or re.fullmatch( r'CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]', upper.split( '.' )[ 0 ] ) ):
            raise ValueError( 'Reserved or duplicate FAT filename: ' + name )
        names.add( upper )
        if not isinstance( data, bytes ) or not data:
            raise ValueError( 'Expected nonempty bytes for ' + name )
        offset = ( 33 + cluster - 2 ) * 512
        if offset + len( data ) > len( image ):
            raise ValueError( 'FAT disk full' )
        alias = ( 'FILE%04dDAT' % number ).encode()
        for entry in _longName( name, alias ):
            root.extend( entry )
        root.extend( struct.pack( '<11sB14xHI', alias, 32, cluster, len( data ) ) )
        if len( root ) > 224 * 32:
            raise ValueError( 'FAT root directory full' )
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
    path = Path( path )
    disk = open( path, 'xb', opener=lambda p, flags: os.open( p, flags, 0o600 ) )
    try:
        with disk:
            disk.write( image )
    except BaseException:
        os.unlink( path )
        raise


_AGENT = """[Unit]
Description=Containernet guest command service
ConditionPathIsExecutable=/usr/sbin/qemu-ga

[Service]
ExecStart=/usr/sbin/qemu-ga -m vsock-listen -p 3:9000
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""


_LINUX_NIC = """
dev=$1 mac=$2 mtu=$3 old=$4 new=$5
read -r actual < "/sys/class/net/$dev/address"
[ "$actual" = "$mac" ] || { echo "Guest MAC changed to $actual" >&2; exit 1; }
if [ -n "$mtu" ]; then ip link set dev "$dev" mtu "$mtu"; fi
if [ -n "$new" ]; then ip link set dev "$dev" up; fi
if [ -n "$old" ]; then ip address del "$old" dev "$dev"; fi
dad=/proc/sys/net/ipv6/conf/$dev/accept_dad
# No duplicate check, which takes the kernel 1 to 2 seconds. BusyBox ip has no nodad.
# The value stays, because the kernel can read it after ip has ended.
case $new in *:*) if [ -e "$dad" ]; then echo 0 > "$dad"; fi;; esac
# replace: the new address can be there already
if [ -n "$new" ]; then ip address replace "$new" dev "$dev"; fi
"""


def _shell( args ):
    if len( args ) == 1 and isinstance( args[ 0 ], ( list, tuple ) ):
        return shlex.join( [ str( arg ) for arg in args[ 0 ] ] )
    return ' '.join( str( arg ) for arg in args )


def _exchange( sock, deadline, request, sync=None ):
    sock.settimeout( _remaining( deadline ) )
    sock.sendall( request + b'\n' )
    data = bytearray()
    while True:
        sock.settimeout( _remaining( deadline ) )
        chunk = sock.recv( 65536 )
        if not chunk:
            raise ConnectionError( 'Guest agent disconnected' )
        data.extend( chunk )
        if len( data ) > 64 * 1024 * 1024:
            raise RuntimeError( 'Oversized guest agent reply' )
        if not data.endswith( b'\n' ):
            continue
        if sync is None:
            return data
        # COM1 can still hold firmware output or a reply to a timed-out request.
        _, marker, reply = data.rpartition( b'\xff' )
        if marker:
            try:
                if json.loads( reply ) == { 'return': sync }:
                    return reply
            except ValueError:
                pass
        data.clear()


def _rpc( sock, deadline, operation, arguments=None ):
    request = json.dumps( dict( execute=operation, arguments=arguments or {} ) )
    try:
        reply = json.loads( _exchange( sock, deadline, request.encode() ) )
    except ( ValueError, RecursionError ) as exc:
        raise RuntimeError( 'Invalid guest agent reply to ' + operation ) from exc
    if not isinstance( reply, dict ) or not ( 'return' in reply or 'error' in reply ):
        raise RuntimeError( 'Invalid guest agent reply to ' + operation )
    if 'error' in reply:
        raise RuntimeError( '%s: %s' % ( operation, reply[ 'error' ] ) )
    return reply[ 'return' ]


def seedFiles( hostname, interfaces, username=None, sshKeys=(), agent=True,
               backend='cloud-hypervisor', gateway=None, userData=None ):
    "Build JSON (a YAML subset) for NoCloud, with addresses matched by MAC."
    meta = { 'instance-id': str( uuid.uuid4() ), 'local-hostname': hostname }
    user = { 'hostname': hostname }
    if agent and backend == 'qemu':
        user[ 'runcmd' ] = [ [ 'systemctl', 'daemon-reload' ],
                             [ 'systemctl', 'start', 'qemu-guest-agent.service' ] ]
    elif agent:
        user[ 'write_files' ] = [ dict( path='/etc/systemd/system/containernet-agent.service',
                                        content=_AGENT ) ]
        user[ 'runcmd' ] = [ [ 'systemctl', 'daemon-reload' ],
                             [ 'systemctl', 'enable', '--now', 'containernet-agent.service' ] ]
    if username:
        user[ 'user' ] = { 'name': username }
    if sshKeys:
        user[ 'ssh_authorized_keys' ] = [ sshKeys ] if isinstance( sshKeys, str ) else list( sshKeys )
    if userData:
        lists = { key: [ *userData[ key ], *user[ key ] ] for key in ( 'write_files', 'runcmd' )
                  if key in userData and key in user }
        user = { **user, **userData, **lists }
    ethernets = {}
    for nic in interfaces:
        if not nic.get( 'managed', True ):
            continue
        config = { 'match': { 'macaddress': nic[ 'mac' ] }, 'mtu': nic[ 'mtu' ] }
        if nic.get( 'ip' ):
            address = ipaddress.ip_interface( nic[ 'ip' ] )
            config[ 'addresses' ] = [ str( address ) ]
            if gateway and gateway in address.network:
                config[ 'routes' ] = [ { 'to': '0.0.0.0/0', 'via': str( gateway ) } ]
                gateway = None
        else:
            config[ 'dhcp4' ] = True
            # The boot waits for the lease only when the guest downloads packages.
            config[ 'optional' ] = 'packages' not in ( userData or {} )
        ethernets[ nic[ 'id' ] ] = config
    if gateway:
        error( '%s: no default route via %s: the seed has no static address on its subnet\n' %
               ( hostname, gateway ) )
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


class GuestCommandError( RuntimeError ):
    "The guest ran a command, and the command failed."


class VMIntf( TCIntf ):
    "Keep the guest address in the topology and off the namespace veth."

    requestedIP = False
    assignedIP = None

    def setIP( self, ipstr, prefixLen=8, overwrite=True ):
        address = ipstr if '/' in ipstr else '%s/%s' % ( ipstr, prefixLen )
        interface = ipaddress.ip_interface( address )
        if getattr( interface, 'scope_id', None ):
            raise ValueError( 'Use an unscoped guest IP address' )
        # Link construction precedes tap creation even on a running VM.
        if self.node.process and self in self.node.taps:
            self.node._requireAgent()
            if not self.params.get( 'managed', True ):
                raise RuntimeError( 'Cannot set an IP on an unmanaged interface' )
            self.node._applyNIC( self, monotonic() + self.node.commandTimeout,
                                 str( interface ), overwrite=overwrite )
        elif self.node.process and self not in self.node.ports:
            raise ValueError( 'Detached VM interface' )
        self.requestedIP = not self.params.pop( '_autoIP', False )
        self.ip = str( interface.ip )
        self.prefixLen = interface.network.prefixlen
        return ''

    def updateIP( self ):
        return self.ip

    def setMAC( self, macstr ):
        if self.node.process:
            raise RuntimeError( 'Cannot change a running VM interface MAC' )
        self.node._checkMac( macstr, self )
        return super().setMAC( macstr )

    def updateMAC( self ):
        return self.mac

    def updateAddr( self ):
        return self.ip, self.mac


class VM( Node ):
    """A KVM guest. The private shell holds the namespaces, while the
       guest and the host side of the link use separate command paths."""

    autoIP = False
    gateway = None
    kernel = initramfs = None
    guestTimeout, guestShell = '/usr/bin/timeout', '/bin/sh'

    def __init__( self, name, image, cpus=2, memory=1024, persistent=False,
                  firmware=None, executable=None, seed=True,
                  username=None, sshKeys=(), bootTimeout=240, windows=False,
                  agent=None, commandTimeout=30, inNamespace=True, privatePids=True,
                  gui=False, reflink=False, diskSize=None, userData=None, **params ):
        Disk.checkMode( persistent, reflink, diskSize )
        if userData and seed is not True:
            raise ValueError( 'userData requires seed=True' )
        if gui and self.backend != 'qemu':
            raise ValueError( 'Graphical consoles require backend=qemu' )
        if firmware is False and self.backend != 'qemu':
            raise ValueError( 'A BIOS boot with firmware=False requires backend=qemu' )
        if { 'cdrom', 'kernel', 'initramfs', 'cmdline' } & set( params ):
            raise ValueError( 'cdrom, kernel, initramfs and cmdline require backend=qemu' )
        self.gui, self.vncSocket = gui, None
        if not inNamespace or not privatePids or params.get( 'privateDirs' ):
            raise ValueError( 'VMs need isolated namespaces and no privateDirs' )
        if type( memory ) is not int or memory <= 0:
            raise ValueError( 'memory must be a positive integer in MiB' )
        self.bootTimeout = _timeout( bootTimeout )
        self.cpus, self.memory = cpus, memory
        self.image, self.persistent = _file( image ), persistent
        self.reflink, self.diskSize = reflink, diskSize
        self.executable = _file( self.executable if executable is None else executable )
        if firmware is False:
            self.firmware = None
        elif self.kernel is None:
            self.firmware = _file( self.firmware if firmware is None else firmware )
        self.seed = seed if seed in ( True, False, None ) else _file( seed )
        self.username, self.sshKeys, self.windows = username, sshKeys, windows
        self.userData = userData
        self.directory = self.process = self.disk = None
        self.apiSocket = self.serialSocket = self.vsockSocket = None
        self.agent = seed is True and not windows if agent is None else agent
        self._serialLock = threading.Lock()
        self.commandTimeout = _timeout( commandTimeout )
        self.lastExitCode = None
        self.taps = {}
        self.removing = set()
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

    def _checkProcess( self ):
        if self.process is None:
            raise RuntimeError( 'VM is not running' )
        if self.process.poll() is not None:
            self.state = 'exited'
            raise RuntimeError( '%s exited (%s): %s' %
                                ( self.backend, self.process.returncode, self._logTail() ) )

    def _logTail( self ):
        "The end of the hypervisor's output, with room for a KVM error and register dump of QEMU."
        return ( self.directory / 'log' ).read_text( errors='replace' )[ -3000: ]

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
        raise TimeoutError( ( '%s timed out waiting for %s. %s\n%s' %
                              ( self.name, description, reason, self._logTail() ) ).rstrip() )

    def config( self, defaultRoute=None, **params ):
        "Guest addresses and the default route are applied at boot."
        self._net( 'ip', 'link', 'set', 'lo', 'up' )
        if defaultRoute is not None:
            self.setDefaultRoute( defaultRoute )
        return {}

    def setDefaultRoute( self, intf=None, _deadline=None ):
        "Route via an IPv4 gateway in the guest, never in its namespace holder."
        if self.windows or not ( self.agent or ( not self.process and self.seed is True ) ):
            raise NotImplementedError( 'VM default routes require Linux with a generated seed or guest agent' )
        try:
            if not isinstance( intf, str ) or not intf.startswith( 'via ' ):
                raise ValueError( 'Expected via <IPv4 address>, not %s' % intf )
            self.gateway = ipaddress.IPv4Address( intf[ 4: ] )
            if self.process:
                self._checkedGuest( [ 'ip', 'route', 'replace', 'default', 'via', str( self.gateway ) ],
                                    _deadline or monotonic() + self.commandTimeout )
        except ( ValueError, GuestCommandError ) as exc:
            error( '%s: cannot set the default route: %s\n' % ( self.name, exc ) )

    def _net( self, *cmd ):
        timeout = 10
        if self.state == 'starting':
            timeout = min( timeout, _remaining( self.bootDeadline ) )
        out, err, code = self.netPexec( list( cmd ), timeout=timeout )
        if code:
            raise RuntimeError( '%s: %s' % ( ' '.join( cmd ), err ) )
        return out

    def guestMac( self, port ):
        "Use a stable locally administered address for each lab, node and port."
        key = ( '%s:%d' % ( self.labName, port ) ).encode()
        return '02:' + hashlib.blake2s( key, digest_size=5 ).digest().hex( ':' )

    def _checkMac( self, mac, intf=None ):
        if not isinstance( mac, str ) or not re.fullmatch( r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', mac ):
            raise ValueError( 'Expected a colon-separated VM MAC address' )
        if any( link.mac.lower() == mac.lower() for link in self.intfList() if link is not intf ):
            raise ValueError( 'Duplicate VM MAC address ' + mac )

    def _observed( self, intfs, deadline ):
        "Resolve only unique MACs from a fresh agent snapshot."
        with self._agent( deadline ) as sock:
            records = _rpc( sock, deadline, 'guest-network-get-interfaces' )
        result = {}
        for intf in intfs:
            mac = intf.mac.lower()
            matches = [ nic for nic in records
                        if nic.get( 'hardware-address', '' ).lower().replace( '-', ':' ) == mac ]
            if not matches:
                continue
            if len( matches ) != 1:
                raise RuntimeError( 'Ambiguous guest MAC address ' + mac )
            nic = matches[ 0 ]
            addresses = [ str( ipaddress.ip_interface( '%s/%s' % ( addr[ 'ip-address' ], addr[ 'prefix' ] ) ) )
                          for addr in nic.get( 'ip-addresses', [] ) ]
            result[ intf.name ] = dict( name=nic[ 'name' ], mac=mac, addresses=addresses )
        return result

    def guestInterfaces( self, intf=None, timeout=None ):
        "Return observed guest names, MACs and CIDRs for all lab links or one."
        self._requireAgent()
        intfs = self.intfList() if intf is None else [ self.intf( intf ) ]
        for link in intfs:
            if link not in self.taps:
                raise ValueError( 'Detached VM interface' )
        seconds = self.commandTimeout if timeout is None else _timeout( timeout )
        result = self._observed( intfs, monotonic() + seconds )
        for link in intfs:
            if link.name not in result:
                raise RuntimeError( 'No guest interface with MAC ' + link.mac )
        return result if intf is None else result[ intfs[ 0 ].name ]

    def _configureNIC( self, intf, deadline ):
        "Leave unrequested fields, DHCP and unmanaged links to the guest."
        managedIP = intf.requestedIP or ( self.kernel and intf.ip )
        ip = '%s/%s' % ( intf.ip, intf.prefixLen ) if managedIP else None
        mtu = intf.params.get( 'mtu' )
        if intf.params.get( 'managed', True ) and ( ip or mtu is not None ):
            self._requireAgent()
            self._applyNIC( intf, deadline, ip, mtu )

    def _applyNIC( self, intf, deadline, ip, mtu=None, overwrite=True ):
        "Wait for a newly visible NIC, configure it, then verify by MAC."
        if intf in self.removing:
            raise RuntimeError( 'VM interface removal is pending' )
        nic = {}

        def visible( _timeout ):
            nic.update( self._observed( [ intf ], deadline ).get( intf.name, {} ) )
            return bool( nic )

        self._wait( visible, deadline, 'guest MAC ' + intf.mac )
        addresses = nic[ 'addresses' ]
        old = intf.assignedIP if ip and overwrite and intf.assignedIP != ip else None
        if old not in addresses:
            old = None
        add = ip if ip not in addresses else None
        if not ( old or add ) and mtu is None:
            if intf.assignedIP != ip:
                intf.assignedIP = None
            return
        if mtu is not None:
            mtu = int( mtu )
        try:
            if self.windows:
                family = 'IPv6' if ip and ':' in ip else 'IPv4'
                self._windowsNIC( nic[ 'mac' ], add, old, mtu, family, deadline )
            else:
                # The removal of old can take ip away too, if the guest had it
                self._linuxNIC( nic, ip if old else add, old, mtu, deadline )
        except RuntimeError as exc:
            observed = self._observed( [ intf ], deadline )
            # udev can rename a hotplugged NIC between discovery and the first write.
            renamed = observed.get( intf.name )
            if self.windows or old or not renamed or renamed[ 'name' ] == nic[ 'name' ]:
                raise RuntimeError( '%s. Observed %s' % ( exc, observed ) ) from exc
            self._linuxNIC( renamed, add, None, mtu, deadline )
        observed = self._observed( [ intf ], deadline ).get( intf.name )
        if ( not observed or ( ip and ip not in observed[ 'addresses' ] )
                or ( old and old in observed[ 'addresses' ] ) ):
            raise RuntimeError( 'Guest configuration failed for %s. Observed %s' %
                                ( intf.name, observed ) )
        if ip and ip != intf.assignedIP:
            intf.assignedIP = add  # Never claim an address already supplied by the guest.

    def _linuxNIC( self, nic, add, old, mtu, deadline ):
        dev = nic[ 'name' ]
        if not dev or '/' in dev or dev in ( '.', '..' ):
            raise RuntimeError( 'Invalid guest interface name' )
        self._checkedGuest( [ 'sh', '-ec', _LINUX_NIC, 'nic', dev, nic[ 'mac' ],
                              str( mtu ) if mtu is not None else '', old or '', add or '' ], deadline )

    def _windowsNIC( self, mac, add, old, mtu, family, deadline ):
        # Only canonical MAC, address and integer literals enter the script.
        mac = bytes.fromhex( mac.replace( ':', '' ) ).hex( '-' )
        script = [
            f"$nic = @(Get-NetAdapter | Where-Object {{ $_.MacAddress -eq '{mac}' }})",
            "if ($nic.Count -ne 1) { throw 'Expected one adapter by MAC' }",
            '$i = $nic[0].ifIndex'
        ]
        if mtu is not None:
            script += [
                f'Set-NetIPInterface -InterfaceIndex $i -AddressFamily {family} '
                f'-NlMtuBytes {mtu} -PolicyStore ActiveStore',
                f'$actual = (Get-NetIPInterface -InterfaceIndex $i -AddressFamily {family}).NlMtu',
                f'if ($actual -ne {mtu}) {{ throw "Expected MTU {mtu}, observed $actual" }}'
            ]

        def create( cidr ):
            address, prefix = cidr.split( '/' )
            return ( 'New-NetIPAddress -InterfaceIndex $i -PolicyStore ActiveStore '
                     f"-IPAddress '{address}' -PrefixLength {prefix} | Out-Null" )

        if old:
            script.append( 'Remove-NetIPAddress -InterfaceIndex $i -PolicyStore ActiveStore '
                           f"-IPAddress '{old.split( '/' )[ 0 ]}' -Confirm:$false" )
        if add:
            # The agent lists tentative addresses before Windows can send traffic.
            address = add.split( '/' )[ 0 ]
            configure = '\n'.join( [
                create( add ),
                'do {',
                f"  $state = (Get-NetIPAddress -InterfaceIndex $i -IPAddress '{address}').AddressState",
                "  if ($state -eq 'Tentative') { Start-Sleep -Milliseconds 100 }",
                "} while ($state -eq 'Tentative')",
                "if ($state -ne 'Preferred') {",
                f"  Remove-NetIPAddress -InterfaceIndex $i -IPAddress '{address}' "
                '-PolicyStore ActiveStore -Confirm:$false',
                '  throw "Address state: $state"',
                '}'
            ] )
            script.append( f'try {{ {configure} }} catch {{ {create( old )}; throw }}' if old else configure )
        self._powershell( '\n'.join( script ), deadline )

    def _tap( self, intf ):
        port = self.ports[ intf ]
        tap = 'tap%d' % port
        dev = intf.name
        if 'mtu' in intf.params:
            self._net( 'ip', 'link', 'set', dev, 'mtu', str( intf.params[ 'mtu' ] ) )
        mtu = json.loads( self._net( 'ip', '-j', 'link', 'show', dev ) )[ 0 ][ 'mtu' ]
        # The tap and the clsact qdiscs outlive the guest, and each start wires them again.
        if intf not in self.taps:
            self._net( 'ip', 'tuntap', 'add', tap, 'mode', 'tap' )
            self.taps[ intf ] = tap
        else:
            self._waitTap( tap )
        self._net( 'ip', 'link', 'set', tap, 'mtu', str( mtu ), 'up' )
        for src, dst in ( ( dev, tap ), ( tap, dev ) ):
            self._net( 'tc', 'qdisc', 'replace', 'dev', src, 'clsact' )
            self._net( 'tc', 'filter', 'del', 'dev', src, 'ingress' )
            self._net( 'tc', 'filter', 'add', 'dev', src, 'ingress', 'matchall',
                       'action', 'mirred', 'egress', 'redirect', 'dev', dst )
        return dict( id='nic%d' % port, tap=tap, mac=intf.mac, mtu=mtu )

    def _waitTap( self, tap ):
        "The kernel can close the tap of QEMU with io_uring only after the exit."
        deadline = monotonic() + 10
        while 'LOWER_UP' in json.loads( self._net( 'ip', '-j', 'link', 'show', tap ) )[ 0 ][ 'flags' ]:
            if monotonic() >= deadline:
                raise RuntimeError( '%s: a hypervisor still holds %s' % ( self.name, tap ) )
            sleep( .05 )

    def attachNIC( self, intf ):
        "Wire the tap before exposing it to the running guest."
        self._checkProcess()
        nic = self._tap( intf )
        device = nic[ 'id' ]
        self._addNIC( nic )
        self._wait( lambda t: self._present( device, t ),
                    monotonic() + 10, 'attachment of ' + device )
        self._configureNIC( intf, monotonic() + self.commandTimeout )

    def detachNIC( self, intf ):
        "ACPI removal is asynchronous. Leave the link intact until it completes."
        if intf not in self.taps:
            return
        device = 'nic%d' % self.ports[ intf ]
        if self.process and self.process.poll() is None and self._present( device, 3 ):
            if intf not in self.removing:
                self._removeNIC( device )
                self.removing.add( intf )
            self._wait( lambda t: not self._present( device, t ),
                        monotonic() + 10, 'removal of ' + device )
        if self.process and self.process.poll() is None:
            self._releaseNIC( device )
        # External cleanup may already have ended the private namespace.
        if self.shell and self.shell.poll() is None:
            self._waitTap( self.taps[ intf ] )
            self._net( 'ip', 'tuntap', 'del', self.taps[ intf ], 'mode', 'tap' )
        self.removing.discard( intf )
        del self.taps[ intf ]

    def _interfaces( self ):
        nics = []
        for intf in self.intfList():
            self._checkMac( intf.mac, intf )
            nic = self._tap( intf )
            if not intf.params.get( 'managed', True ):
                nic[ 'managed' ] = False
            elif intf.ip:
                nic[ 'ip' ] = '%s/%s' % ( intf.ip, intf.prefixLen )
                if self.seed is True and not self.windows:
                    intf.assignedIP = nic[ 'ip' ]
            nics.append( nic )
        return nics

    def _command( self, deadline ):
        directory = self.directory
        self.apiSocket = directory / 'api'
        self.serialSocket = directory / 'serial'
        self.disk = Disk( self.image, directory, self.persistent,
                          _remaining( deadline ), self.mnexec(), reflink=self.reflink,
                          size=self.diskSize )
        nics = self._interfaces()
        seed = self.seed
        if seed is True:
            seed = directory / 'seed.img'
            files = seedFiles( self.name, nics, self.username, self.sshKeys, self.agent, self.backend,
                               self.gateway, self.userData )
            writeFatDisk( seed, files )
        return self._launch( nics, seed )

    def start( self ):
        "Apply one deadline to disk preparation, VMM startup and guest readiness."
        if self.process:
            self._checkProcess()
            return
        self.bootDeadline = deadline = monotonic() + self.bootTimeout
        if not os.access( '/dev/kvm', os.R_OK | os.W_OK ) or not Path( '/dev/kvm' ).is_char_device():
            raise RuntimeError( 'VM nodes need /dev/kvm and nested KVM in a VM' )
        _VM_ROOT.mkdir( mode=0o700, parents=True, exist_ok=True )
        if not _private( _VM_ROOT ):
            raise PermissionError( 'Unsafe Containernet VM directory: %s' % _VM_ROOT )
        directory = _VM_ROOT / ( 'vm-' + uuid.uuid4().hex )
        directory.mkdir( mode=0o700 )
        self.directory = directory
        try:
            self.state = 'starting'
            self.removing.clear()
            with ( directory / 'owner' ).open( 'x' ) as marker, ( directory / 'log' ).open( 'wb' ) as log:
                fcntl.flock( marker, fcntl.LOCK_EX )
                marker.write( 'containernet-vm %s %s' % ( directory.name, self.lab ) )
                marker.flush()
                cmd = self._command( deadline )
                _remaining( deadline )
                # The launcher can outlive the lab driver after an interruption.
                locks = [ marker.fileno() ]
                if not self.disk.lock.closed:
                    locks.append( self.disk.lock.fileno() )
                self.process = Node.popen( self, cmd, stdin=subprocess.DEVNULL,
                                           pass_fds=locks, stdout=log, stderr=log )
            self._wait( self._running, deadline, 'guest boot' )
            self.state = 'booted'
            self._ready( deadline )
            if self.agent and ( self.windows or self.seed is not True ):
                for intf in self.intfList():
                    self._configureNIC( intf, deadline )
                if self.gateway:
                    self.setDefaultRoute( 'via %s' % self.gateway, deadline )
        except BaseException as exc:
            try:
                if self.process and isinstance( exc, TimeoutError ):
                    self._showGuest()
            finally:
                self.shutdown( graceful=False )
            raise

    def _showGuest( self ):
        "Show if the guest hangs or is only slow, before the cleanup removes it."
        try:
            waits = []
            for tid in ( Path( self.cgroupPath ) / 'cgroup.threads' ).read_text().split():
                with suppress( OSError ):  # The thread can end meanwhile.
                    waits.append( '%s %s' % ( Path( '/proc', tid, 'comm' ).read_text().strip(),
                                              Path( '/proc', tid, 'wchan' ).read_text() ) )
            # First, because a deadlock of the hypervisor also stops its API, which has some counters.
            error( '*** The threads of %s wait in: %s\n' % ( self.name, ', '.join( waits ) ) )
            before = self._counters()
            sleep( 3 )
            total = self._counters()
            changes = { key: value - before.get( key, 0 ) for key, value in total.items() }
            error( '*** %s has used %.1f s of CPU time. In 3 s: %s\nSince the start: %s\n' %
                   ( self.name, self.cpuStat()[ 'usage_usec' ] / 1e6,
                     ', '.join( '%s %+d' % change for change in changes.items() if change[ 1 ] ) or 'nothing',
                     ', '.join( '%s %d' % count for count in total.items() if count[ 1 ] ) ) )
        except ( OSError, RuntimeError, ValueError, http.client.HTTPException ) as exc:
            error( '*** Cannot show the counters of %s: %s\n' % ( self.name, exc ) )
        # With an intact file, the memory of a guest with a corrupt kernel is wrong.
        for option, path in zip( self.process.args, self.process.args[ 1: ] ):
            if option in ( '--kernel', '--initramfs', '-kernel', '-initrd' ):
                try:
                    with open( path, 'rb' ) as boot:
                        digest = hashlib.file_digest( boot, 'sha256' ).hexdigest()
                        error( '*** %s booted %s: %d bytes, SHA-256 %s\n' % ( self.name, path, boot.tell(), digest ) )
                except OSError as exc:
                    error( '*** Cannot read the boot file of %s: %s\n' % ( self.name, exc ) )

    def _counters( self ):
        "The CPU time of each thread of the hypervisor and the counters of KVM for the guest."
        counters = {}
        for tid in ( Path( self.cgroupPath ) / 'cgroup.threads' ).read_text().split():
            with suppress( OSError ):  # The thread can end meanwhile.
                # Without task/, the time is the one of the whole process.
                text = Path( '/proc', tid, 'task', tid, 'stat' ).read_text()
                name, state = text.split( ' (', 1 )[ 1 ].rsplit( ') ', 1 )
                ticks = sum( map( int, state.split()[ 11:13 ] ) )
                counters[ 'CPU time of %s %s (ms)' % ( name, tid ) ] = ticks * 1000 // os.sysconf( 'SC_CLK_TCK' )
            # The name has the thread that made the VM.
            for path in Path( '/sys/kernel/debug/kvm' ).glob( tid + '-*/*' ):
                # Not the directories of the CPUs and the histograms
                with suppress( OSError, ValueError ):
                    counters[ 'KVM ' + path.name ] = int( path.read_text() )
        return counters

    def serial( self, timeout=None ):
        "Connect to the serial port even when no guest agent is available."
        self._checkProcess()
        if self.windows and self.agent:
            raise RuntimeError( 'COM1 is reserved for qemu-ga' )
        return _connect( self.serialSocket, timeout )

    @contextmanager
    def _agent( self, deadline ):
        if not self.windows and self.backend == 'cloud-hypervisor':
            with _connect( self.vsockSocket, _remaining( deadline ) ) as sock:
                if not _exchange( sock, deadline, b'CONNECT 9000' ).startswith( b'OK ' ):
                    raise ConnectionError( 'No qemu-ga listener on vsock port 9000' )
                yield sock
            return
        # A serial port can serve only one command at a time.
        if not self._serialLock.acquire( timeout=_remaining( deadline ) ):
            raise TimeoutError( 'Timed out waiting for the guest agent port' )
        try:
            port = self.serialSocket if self.windows else self.agentSocket
            with _connect( port, _remaining( deadline ) ) as sock:
                token = monotonic_ns()
                sync = dict( execute='guest-sync-delimited', arguments=dict( id=token ) )
                # End a truncated JSON string before sending the sync request.
                _exchange( sock, deadline, b'\xff\n' + json.dumps( sync ).encode(), sync=token )
                yield sock
        finally:
            self._serialLock.release()

    def _ready( self, deadline ):
        if self.agent:
            def ping( timeout ):
                end = monotonic() + timeout
                with self._agent( end ) as sock:
                    _rpc( sock, end, 'guest-ping' )
                return True
            transport = 'COM1' if self.windows else self.transport
            self._wait( ping, deadline, 'qemu-ga on ' + transport )
            self.state = 'ready'

    def _requireAgent( self ):
        self._checkProcess()
        if self.state != 'ready':
            raise RuntimeError( 'Guest commands require qemu-ga. Use serial() for this guest.' )

    def _checkedGuest( self, command, deadline ):
        out, err, code = self.pexec( command, timeout=_remaining( deadline ) )
        if code:
            raise GuestCommandError( 'Guest command failed (%s): %s' % ( code, err.strip() or out.strip() ) )
        return out

    def _powershell( self, script, deadline ):
        script = "$ErrorActionPreference='Stop'; " + script
        encoded = base64.b64encode( script.encode( 'utf-16le' ) ).decode()
        return self._checkedGuest( [ r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe',
                                     '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded ],
                                   deadline )

    def _copyParams( self, guest, overwrite, timeout ):
        self._requireAgent()
        if type( overwrite ) is not bool:
            raise ValueError( 'overwrite must be True or False' )
        path = PureWindowsPath( guest ) if self.windows else Path( guest )
        if ( not path.is_absolute() or path.name in ( '', '..' ) or '\0' in str( path )
             or os.fspath( guest ).endswith( ( '/', '/.', '\\', '\\.' ) if self.windows else ( '/', '/.' ) ) ):
            raise ValueError( 'Expected an absolute guest file path' )
        return path, monotonic() + ( self.commandTimeout if timeout is None else _timeout( timeout ) )

    @contextmanager
    def _guestFile( self, path, mode, deadline ):
        handle = None
        try:
            with self._agent( deadline ) as sock:
                opened = _rpc( sock, deadline, 'guest-file-open', dict( path=str( path ), mode=mode ) )
                if type( opened ) is not int or opened < 0:
                    raise ValueError( 'Invalid guest-file-open handle' )
                handle = opened

                def request( operation, **arguments ):
                    return _rpc( sock, deadline, 'guest-file-' + operation, dict( handle=handle, **arguments ) )

                yield request
                request( 'close' )
        except BaseException:
            # Release the serial lock and resync before closing a stalled transfer.
            if handle is not None:
                cleanup = monotonic() + 2
                with suppress( Exception ), self._agent( cleanup ) as agent:
                    _rpc( agent, cleanup, 'guest-file-close', dict( handle=handle ) )
            raise

    def _finishUpload( self, stage, destination, overwrite, deadline ):
        "Publish a staged file atomically, or delete it on error."
        if self.windows:
            def literal( path ):
                data = base64.b64encode( str( path ).encode() ).decode()
                return "[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('%s'))" % data

            script = '$src=' + literal( stage ) + '; '
            if destination is None:
                script += '[IO.File]::Delete($src)'
            else:
                script += '$dst=' + literal( destination ) + '; '
                if overwrite:
                    script += ( 'if ([IO.File]::Exists($dst)) { '
                                '[IO.File]::Replace($src,$dst,[NullString]::Value); exit 0 }; ' )
                script += '[IO.File]::Move($src,$dst)'
            self._powershell( script, deadline )
        else:
            src = shlex.quote( str( stage ) )
            command = 'rm -f -- ' + src
            if destination is not None:
                paths = src + ' ' + shlex.quote( str( destination ) )
                command = 'mv -fT -- ' + paths if overwrite else 'ln -T -- ' + paths + ' && ' + command
            self._checkedGuest( command, deadline )

    def copyTo( self, source, destination, *, overwrite=False, timeout=None ):
        "Upload one host file to an absolute guest path. Refuse replacement by default."
        destination, deadline = self._copyParams( destination, overwrite, timeout )
        stage = destination.with_name( '.containernet-' + uuid.uuid4().hex )
        with open( source, 'rb' ) as stream:
            # qemu-ga can create world-writable files regardless of the Linux umask.
            if not self.windows:
                self._checkedGuest( 'umask 077; set -C; : > ' + shlex.quote( str( stage ) ), deadline )
            try:
                with self._guestFile( stage, 'wb' if self.windows else 'r+b', deadline ) as request:
                    # Larger base64 requests can overrun the Windows COM1 input buffer.
                    while data := stream.read( 2048 if self.windows else 65536 ):
                        while data:
                            buf = base64.b64encode( data ).decode()
                            count = request( 'write', **{ 'buf-b64': buf } )[ 'count' ]
                            if type( count ) is not int or not 0 < count <= len( data ):
                                raise ValueError( 'Invalid guest-file-write count' )
                            data = data[ count: ]
                    request( 'flush' )
                self._finishUpload( stage, destination, overwrite, deadline )
            except BaseException:
                with suppress( Exception ):
                    self._finishUpload( stage, None, False, monotonic() + 2 )
                raise

    def copyFrom( self, source, destination, *, overwrite=False, timeout=None ):
        "Download one guest file to the specified host path. Refuse replacement by default."
        source, deadline = self._copyParams( source, overwrite, timeout )
        if not overwrite and os.path.lexists( destination ):
            raise FileExistsError( destination )
        stream = NamedTemporaryFile( dir=Path( destination ).parent, delete=False )
        try:
            with stream, self._guestFile( source, 'rb', deadline ) as request:
                while True:
                    result = request( 'read', count=65536 )
                    data = base64.b64decode( result.get( 'buf-b64', '' ), validate=True )
                    count, eof = result[ 'count' ], result[ 'eof' ]
                    if ( type( count ) is not int or count != len( data ) or count > 65536
                         or type( eof ) is not bool or not ( count or eof ) ):
                        raise ValueError( 'Invalid guest-file-read reply' )
                    stream.write( data )
                    if eof:
                        break
            _remaining( deadline )
            if overwrite:
                os.replace( stream.name, destination )
            else:
                os.link( stream.name, destination )
        finally:
            Path( stream.name ).unlink( missing_ok=True )

    def _waitExec( self, sock, deadline, pid, cancel=None ):
        "Stop the guest timeout wrapper on its own agent connection and reap both jobs."
        while True:
            status = _rpc( sock, deadline, 'guest-exec-status', { 'pid': pid } )
            if status[ 'exited' ]:
                return status
            if cancel and cancel.is_set():
                cancel = None
                if self.windows:
                    stop = dict( path=r'C:\Windows\System32\taskkill.exe',
                                 arg=[ '/F', '/PID', str( pid ), '/FI', 'IMAGENAME eq cnet-timeout.exe' ] )
                else:
                    # GNU timeout forwards TERM to the child process group.
                    stop = dict( path=self.guestShell, arg=[ '-c', 'kill -TERM "$1"', 'kill', str( pid ) ] )
                with suppress( RuntimeError ):  # If unavailable, the wrapper still enforces the deadline.
                    helper = _rpc( sock, deadline, 'guest-exec', stop )
                    self._waitExec( sock, deadline, helper[ 'pid' ] )
            sleep( min( .05, _remaining( deadline ) ) )

    def pexec( self, *args, timeout=None, _cancel=None, _deadline=None, **_kwargs ):
        "Run a bounded guest command and return stdout, stderr and status."
        self._requireAgent()
        seconds = self.commandTimeout if timeout is None else _timeout( timeout )
        deadline = monotonic() + seconds
        if _deadline is not None:
            deadline = min( deadline, _deadline )
        request = { 'capture-output': True }
        if self.windows and len( args ) == 1 and isinstance( args[ 0 ], ( list, tuple ) ):
            path, *argv = map( str, args[ 0 ] )
            request.update( path=path, arg=argv )
        elif self.windows:
            # GLib escapes embedded quotes in argv with backslashes that cmd.exe keeps.
            script = _shell( args ) + '\r\nexit %errorlevel%\r\n'
            request.update( path=r'C:\Windows\System32\cmd.exe', arg=[ '/d', '/q', '/k', 'echo off' ] )
            request[ 'input-data' ] = base64.b64encode( script.encode() ).decode()
        with self._agent( deadline ) as sock:
            if _cancel and _cancel.is_set():
                self.lastExitCode = 130
                return '', '', 130
            if self.windows:
                # Waiting for COM1 and synchronizing the agent use the same deadline.
                millis = math.ceil( _remaining( deadline ) * 1000 )
                if millis >= 0xffffffff:
                    raise ValueError( 'Windows timeout must be below 4294967295 ms' )
                line = subprocess.list2cmdline( [ request[ 'path' ], *request[ 'arg' ] ] )
                request.update( path=r'C:\Program Files\QGA\cnet-timeout.exe',
                                arg=[ str( millis ), line ] )
            else:
                duration = '%.6f' % max( .000001, _remaining( deadline ) )
                request.update( path=self.guestTimeout,
                                arg=[ '-k', '1', duration, self.guestShell, '-c', _shell( args ) ] )
            # Async commands stay busy through the one-second kill grace and the final status.
            if _cancel:
                deadline += 2
            result = _rpc( sock, deadline, 'guest-exec', request )
            status = self._waitExec( sock, deadline, result[ 'pid' ], _cancel )
        if status.get( 'out-truncated' ) or status.get( 'err-truncated' ):
            raise RuntimeError( 'Guest agent truncated command output' )

        def output( key ):
            return base64.b64decode( status.get( key, '' ) ).decode( errors='replace' )

        code = status.get( 'exitcode', 128 + status.get( 'signal', 0 ) )
        self.lastExitCode = code
        return output( 'out-data' ), output( 'err-data' ), code

    def cmd( self, *args, **kwargs ):
        out, err, _ = self.pexec( *args, **kwargs )
        return out + err

    def sendCmd( self, *args, **kwargs ):
        "Wake the CLI poller when guest-exec-status has the entire output."
        self._requireAgent()
        if self.waiting:
            raise RuntimeError( 'A guest command is already pending' )
        self.lastCmd = _shell( args )
        cancel = self._cancel = threading.Event()
        self.waiting = True
        self.stdout, wake = socket.socketpair()
        self.outToNode[ self.stdout.fileno() ] = self
        result = self._result = Future()

        def execute():
            with wake:
                try:
                    result.set_result( self.cmd( *args, _cancel=cancel, **kwargs ) )
                except BaseException as exc:
                    result.set_exception( exc )
                # Closing the socket wakes poll() even for empty output.

        threading.Thread( target=execute, daemon=True ).start()

    def _finishCommand( self ):
        if self.waiting:
            self.waiting = False
            self.outToNode.pop( self.stdout.fileno(), None )
            self.stdout.close()
            self.stdout = self.stdin

    def monitor( self, timeoutms=None, findPid=True ):
        if not self.waiting:
            return ''
        poller = select.poll()
        poller.register( self.stdout, select.POLLIN )
        if not poller.poll( timeoutms ):
            return ''
        self._finishCommand()
        return self._result.result()

    def write( self, data ):
        "Never send CLI input to the namespace holder."
        if data == chr( 3 ) and self.waiting:
            self._cancel.set()

    def shutdown( self, graceful=True ):
        "Release disks only after the launcher and the hypervisor exit."
        process = self.process
        if process and process.poll() is None:
            reason = None
            if graceful:
                try:
                    self._powerButton()
                    process.wait( timeout=30 )
                except subprocess.TimeoutExpired:
                    reason = 'no power-off within 30 seconds'
                except ( OSError, RuntimeError, http.client.HTTPException ) as exc:
                    reason = exc
            if process.poll() is None:
                if reason:
                    warn( '*** Forced stop of %s: %s\n' % ( self.name, reason ) )
                process.terminate()
                try:
                    process.wait( timeout=2 )
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait( timeout=3 )
        if self.directory:
            # A killed launcher does not wait for the hypervisor.
            _cleanVM( self.directory )
            self.directory = None
        self.process = None
        if self.disk:
            self.disk.close()
            self.disk = None
        self.state = 'stopped'

    def terminate( self ):
        self._finishCommand()
        self.shutdown()
        super().terminate()


class CloudHypervisor( VM ):
    "Cloud Hypervisor with HTTP control and a vsock guest agent."

    backend = 'cloud-hypervisor'
    transport = 'vsock 3:9000'
    executable = '/usr/local/bin/cloud-hypervisor'
    firmware = '/usr/local/share/cloud-hypervisor/CLOUDHV.fd'

    def _api( self, operation, body=None, timeout=3 ):
        client = http.client.HTTPConnection( 'localhost' )
        try:
            client.sock = _connect( self.apiSocket, timeout )
            client.request( 'GET' if operation in ( 'info', 'counters' ) else 'PUT',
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

    def _running( self, timeout ):
        return self._api( 'info', timeout=timeout )[ 'state' ] == 'Running'

    def _counters( self ):
        counters = super()._counters()
        for device, values in self._api( 'counters' ).items():
            counters.update( ( '%s %s' % ( device, key ), value ) for key, value in values.items()
                             if isinstance( value, int ) )
        return counters

    def _showGuest( self ):
        super()._showGuest()
        output, end = b'', monotonic() + 3
        try:
            # The first connection gets the output since the start, up to 1 MiB.
            with self.serial( timeout=3 ) as port, suppress( TimeoutError ):
                while data := port.recv( 65536 ):
                    output += data
                    port.settimeout( _remaining( end ) )
            lines = [ line.decode() for line in re.findall( rb'[\t -~]+', output ) ]
            error( '*** The end of the serial output of %s:\n%s\n' %
                   ( self.name, '\n'.join( lines[ -70: ] ) or 'nothing' ) )
        except ( OSError, RuntimeError ) as exc:
            error( '*** Cannot show the serial output of %s: %s\n' % ( self.name, exc ) )

    def _powerButton( self ):
        self._api( 'power-button', timeout=2 )

    def _present( self, device, timeout ):
        return device in self._api( 'info', timeout=timeout )[ 'device_tree' ]

    def _addNIC( self, nic ):
        self._api( 'add-net', nic )

    def _removeNIC( self, device ):
        # A CPU of the guest that sets up the device meanwhile can deadlock Cloud Hypervisor (its issue 9463).
        try:
            try:
                self._api( 'pause', timeout=10 )
            except RuntimeError:
                # A CPU waited for the activation of a device. The next pause does that activation first.
                self._api( 'pause', timeout=10 )
            self._api( 'remove-device', { 'id': device } )
        except BaseException:
            with suppress( Exception ):  # The first error is the cause.
                self._api( 'resume' )
            raise
        self._api( 'resume' )

    def _releaseNIC( self, device ):
        "Cloud Hypervisor releases the tap backend with the device."

    def _launch( self, nics, seed ):
        self.vsockSocket = self.directory / 'vsock'
        cpu = 'boot=%s' % self.cpus + ( ',kvm_hyperv=on' if self.windows else '' )
        if self.kernel:
            boot = [ '--kernel', str( self.kernel ), '--cmdline', self.cmdline ]
            if self.initramfs:
                boot.extend( [ '--initramfs', str( self.initramfs ) ] )
        else:
            boot = [ '--firmware', str( self.firmware ) ]
        cmd = [ str( self.executable ), '--api-socket', 'path=' + str( self.apiSocket ),
                *boot, '--cpus', cpu,
                '--memory', 'size=%dM' % self.memory, '--console', 'off',
                '--serial', 'socket=' + str( self.serialSocket ),
                '--vsock', 'cid=3,socket=' + str( self.vsockSocket ),
                '--disk', 'path=%s,image_type=%s' % ( self.disk.path, self.disk.kind ) ]
        if self.disk.overlay:
            cmd[ -1 ] += ',backing_files=on'
        if seed:
            cmd.append( 'path=%s,image_type=raw,readonly=on' % seed )
        if nics:
            cmd.append( '--net' )
            cmd.extend( 'tap={tap},mac={mac},id={id},mtu={mtu}'.format( **nic ) for nic in nics )
        return cmd


class MicroVM( CloudHypervisor ):
    "Linux direct boot from a prepared disk or a converted Docker filesystem."

    firmware = None
    assets = Path( '/usr/local/share/containernet/microvm' )

    def __init__( self, name, image, kernel=None, initramfs=None, cmdline=None,
                  cpus=1, memory=256, agent=True, rootfs=None, seed=False, **params ):
        for option in ( 'backend', 'firmware', 'windows', 'gui' ):
            if option in params:
                raise ValueError( 'MicroVMs do not support ' + option )
        if seed is not True and ( 'username' in params or 'sshKeys' in params ):
            raise ValueError( 'username and sshKeys require seed=True' )
        if ( image is None ) == ( rootfs is None ):
            raise ValueError( 'Supply exactly one of image or rootfs' )
        self.converted = rootfs is not None
        if self.converted:
            if seed is not False:
                raise ValueError( 'The bundled init does not read seed disks' )
            if kernel is not None or initramfs is not None or cmdline is not None or not agent:
                raise ValueError( 'A converted rootfs uses the bundled Linux kernel, initramfs and agent' )
            if params.get( 'persistent' ) or params.get( 'reflink' ):
                raise ValueError( 'A converted rootfs requires a disposable overlay' )
            image, kernel, initramfs = _file( rootfs ), self.assets / 'kernel', self.assets / 'initramfs'
            if not kernel.is_file() or not initramfs.is_file():
                raise FileNotFoundError( 'Install the guest bundle with the playbook option -e microvm=true' )
            with image.open( 'rb' ) as disk:
                disk.seek( 1024 + 56 )  # ext superblock magic
                if disk.read( 2 ) != b'\x53\xef':
                    raise ValueError( 'Expected a raw ext4 disk from util/prepare-microvm' )
            # earlyprintk: a stop before the start of the console leaves its reason on the port too.
            cmdline = 'console=ttyS0 earlyprintk=ttyS0 panic=1'
            self.guestTimeout, self.guestShell = '/run/cnet/bin/timeout', '/run/cnet/bin/sh'
        elif not isinstance( seed, bool ):
            seed = _file( seed )
            with seed.open( 'rb' ) as disk:
                if _diskType( disk ) != 'raw':
                    raise ValueError( 'Expected a raw seed disk' )
        if kernel is None:
            raise ValueError( 'Direct disk boot requires image and kernel' )
        if cmdline is None:
            raise ValueError( 'Supply the Linux kernel command line with cmdline=' )
        self.kernel, self.cmdline = _file( kernel ), cmdline
        self.initramfs = _file( initramfs ) if initramfs is not None else None
        super().__init__( name, image, cpus=cpus, memory=memory, seed=seed, agent=agent, **params )

    def _checkedGuest( self, command, deadline ):
        if self.converted:
            command = 'PATH=/run/cnet/bin; ' + _shell( ( command, ) )
        return super()._checkedGuest( command, deadline )

    def _ready( self, deadline ):
        super()._ready( deadline )
        if self.converted:
            self._checkedGuest( [ '/run/cnet/bin/hostname', self.name ], deadline )

    def _powerButton( self ):
        if not self.converted:
            return super()._powerButton()
        # BusyBox init powers off on SIGUSR2. Let the agent reply before it exits.
        deadline = monotonic() + 2
        with self._agent( deadline ) as sock:
            _rpc( sock, deadline, 'guest-exec',
                  dict( path=self.guestShell, arg=[ '-c', '/run/cnet/bin/sleep 0.1; kill -USR2 1' ] ) )


class QEMU( VM ):
    "Direct QEMU/KVM with a private QMP monitor and optional VNC display."

    backend = 'qemu'
    transport = 'virtio-serial'
    executable = '/usr/bin/qemu-system-x86_64'
    firmware, variables = '/usr/share/OVMF/OVMF_CODE_4M.fd', '/usr/share/OVMF/OVMF_VARS_4M.fd'
    if os.path.exists( '/usr/libexec/qemu-kvm' ):  # Rocky Linux
        executable = '/usr/libexec/qemu-kvm'
        firmware, variables = '/usr/share/edk2/ovmf/OVMF_CODE.fd', '/usr/share/edk2/ovmf/OVMF_VARS.fd'
    bootOptions = []

    def __init__( self, name, image, *args, cdrom=None, kernel=None, initramfs=None, cmdline=None, **params ):
        boot = []
        if cdrom is not None:
            # Not IDE: OVMF leaves its ports off with -kernel. An installed disk boots before the CD.
            boot += [ '-drive', 'if=none,id=cd,format=raw,media=cdrom,readonly=on,file=%s' % _file( cdrom ),
                      '-device', 'virtio-scsi-pci', '-device', 'scsi-cd,drive=cd,bootindex=2' ]
        if kernel is not None:
            boot += [ '-kernel', str( _file( kernel ) ) ]
        if initramfs is not None:
            boot += [ '-initrd', str( _file( initramfs ) ) ]
        if cmdline is not None:
            boot += [ '-append', cmdline ]
        super().__init__( name, image, *args, **params )
        self.bootOptions = boot

    def _qmp( self, operation, timeout=3, **arguments ):
        "Negotiate QMP on a fresh connection. Events may precede any reply."
        deadline = monotonic() + timeout
        with _connect( self.apiSocket, timeout ) as sock, sock.makefile( 'rb' ) as stream:
            def receive():
                while True:
                    sock.settimeout( _remaining( deadline ) )
                    line = stream.readline( 1024 * 1024 )
                    if not line:
                        raise ConnectionError( 'QMP disconnected' )
                    message = json.loads( line )
                    if 'event' not in message:
                        return message

            if 'QMP' not in receive():
                raise RuntimeError( 'Missing QMP greeting' )
            for cmd, args in ( ( 'qmp_capabilities', {} ), ( operation, arguments ) ):
                request = dict( execute=cmd, arguments=args )
                sock.sendall( json.dumps( request ).encode() + b'\n' )
                reply = receive()
                if 'error' in reply:
                    raise RuntimeError( '%s: %s' % ( cmd, reply[ 'error' ] ) )
            return reply[ 'return' ]

    def _running( self, timeout ):
        return self._qmp( 'query-status', timeout )[ 'running' ]

    def _showGuest( self ):
        super()._showGuest()
        try:
            for pause in 3, 0:
                registers = self._qmp( 'human-monitor-command', timeout=10,
                                       **{ 'command-line': 'info registers -a' } )
                error( '*** %s has used %.1f s of CPU time. Its CPUs:\n%s\n' %
                       ( self.name, self.cpuStat()[ 'usage_usec' ] / 1e6,
                         '\n'.join( re.findall( r'^(?:CPU#|[ER]IP=).*\S', registers, re.M ) ) ) )
                sleep( pause )
            if self.gui:
                picture = self.directory / 'screen.png'
                self._qmp( 'screendump', timeout=10, filename=str( picture ), format='png' )
                image = picture.read_bytes()
                with NamedTemporaryFile( prefix=self.name + '-', suffix='.png', delete=False ) as screen:
                    screen.write( image )
                error( '*** The screen of %s: %s\n' % ( self.name, screen.name ) )
        except ( OSError, RuntimeError, ValueError ) as exc:
            error( '*** Cannot show the state of %s: %s\n' % ( self.name, exc ) )

    def _powerButton( self ):
        self._qmp( 'system_powerdown', timeout=2 )

    def _present( self, device, timeout ):
        devices = self._qmp( 'qom-list', timeout, path='/machine/peripheral' )
        return any( item[ 'name' ] == device for item in devices )

    @staticmethod
    def _nic( nic ):
        tap = dict( id=nic[ 'tap' ], ifname=nic[ 'tap' ], script='no', downscript='no' )
        card = dict( id=nic[ 'id' ], netdev=nic[ 'tap' ], mac=nic[ 'mac' ],
                     host_mtu=nic[ 'mtu' ], romfile='' )
        return tap, card

    def _addNIC( self, nic ):
        tap, card = self._nic( nic )
        self._qmp( 'netdev_add', type='tap', **tap )
        self.netdevs[ nic[ 'id' ] ] = nic[ 'tap' ]
        self._qmp( 'device_add', driver='virtio-net-pci', **card )

    def _removeNIC( self, device ):
        self._qmp( 'device_del', id=device )

    def _releaseNIC( self, device ):
        # The tap backend outlives the PCI card, even on failed device_add.
        if device in self.netdevs:
            self._qmp( 'netdev_del', id=self.netdevs[ device ] )
            del self.netdevs[ device ]

    def _launch( self, nics, seed ):
        def options( driver, fields ):
            return ','.join( [ driver ] + [ '%s=%s' % pair for pair in fields.items() ] )

        # The conventional PCI bus supports ACPI hotplug without preallocating slots.
        cpu = 'host'
        if self.windows:
            cpu += ',hv_relaxed,hv_vapic,hv_time,hv_spinlocks=0x1fff'
        cmd = [ str( self.executable ), '-no-user-config', '-nodefaults',
                '-machine', 'pc,accel=kvm', '-cpu', cpu, '-smp', str( self.cpus ),
                '-m', str( self.memory ), '-display', 'none',
                '-qmp', 'unix:%s,server=on,wait=off' % self.apiSocket,
                '-serial', 'unix:%s,server=on,wait=off' % self.serialSocket,
                '-drive', 'if=none,id=disk,discard=unmap,format=%s,file=%s' % ( self.disk.kind, self.disk.path ),
                '-device', 'virtio-blk-pci,drive=disk,bootindex=1' ]
        # Without a pflash drive, QEMU starts its own BIOS.
        if self.firmware:
            variables = self.directory / 'vars.fd'
            shutil.copyfile( self.variables, variables )
            cmd += [ '-drive', 'if=pflash,format=raw,readonly=on,file=%s' % self.firmware,
                     '-drive', 'if=pflash,format=raw,file=%s' % variables ]
        if self.windows:
            # Match the modern VirtIO PCI IDs used when preparing Windows on Cloud Hypervisor.
            cmd += [ '-global', 'virtio-pci.disable-legacy=on' ]
            if self.agent:
                # Keep ACPI COM1 outside OVMF's console ports at 0x3f8 and 0x2f8.
                cmd += [ '-global', 'isa-serial.iobase=0x3e8' ]
        if seed:
            cmd += [ '-drive', 'if=none,id=seed,format=raw,readonly=on,file=%s' % seed,
                     '-device', 'virtio-blk-pci,drive=seed' ]
        if self.agent and not self.windows:
            self.agentSocket = self.directory / 'agent'
            cmd += [ '-chardev', 'socket,id=ga,path=%s,server=on,wait=off' % self.agentSocket,
                     '-device', 'virtio-serial-pci',
                     '-device', 'virtserialport,chardev=ga,name=org.qemu.guest_agent.0' ]
        if self.gui:
            self.vncSocket = self.directory / 'vnc'
            cmd += [ '-device', 'VGA', '-device', 'qemu-xhci', '-device', 'usb-tablet',
                     '-vnc', 'unix:%s' % self.vncSocket ]
        self.netdevs = {}
        for nic in nics:
            tap, card = self._nic( nic )
            cmd += [ '-netdev', options( 'tap', tap ), '-device', options( 'virtio-net-pci', card ) ]
            self.netdevs[ nic[ 'id' ] ] = nic[ 'tap' ]
        # Last, because the PCI slot of a NIC gives it its name in the guest.
        return cmd + self.bootOptions
