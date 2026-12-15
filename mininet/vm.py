"""Cloud Hypervisor guests and NoCloud disks for Containernet."""

import fcntl
import ipaddress
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import uuid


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
