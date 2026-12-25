#!/usr/bin/env python3

"""
Mininet runner
author: Brandon Heller (brandonh@stanford.edu)

To see options, in the containernet directory:
  sudo venv/bin/mn -h

Example to pull custom params (topo, switch, etc.) from a file,
run in the containernet directory:
  sudo venv/bin/mn --custom examples/vlanhost.py --host vlan,vlan=1000
"""

import os
import sys
import time

from optparse import ( OptionParser,  # pylint: disable=deprecated-module
                       SUPPRESS_HELP )
from sys import exit  # pylint: disable=redefined-builtin

from mininet.clean import CleanupError, cleanup
import mininet.cli
from mininet.control import send, detach, validTimeout
import mininet.mcpserver
from mininet.log import lg, LEVELS, info, debug, warn, error, output
from mininet.net import Mininet, VERSION
from mininet.node import ( Host, CPULimitedHost, OVSController,
                           RemoteController, findController,
                           DefaultController, NullController,
                           OVSSwitch, OVSBridge )
from mininet.nodelib import LinuxBridge
from mininet.link import Link, TCLink, OVSLink
from mininet.topo import ( SingleSwitchTopo, LinearTopo,
                           SingleSwitchReversedTopo, MinimalTopo )
from mininet.topolib import TreeTopo, TorusTopo
from mininet.util import ( customClass, splitArgs, buildTopo,
                           removed, checkLab, lockLab, LabInUse )


# built in topologies, created only when run
TOPODEF = 'minimal'
TOPOS = { 'minimal': MinimalTopo,
          'linear': LinearTopo,
          'reversed': SingleSwitchReversedTopo,
          'single': SingleSwitchTopo,
          'tree': TreeTopo,
          'torus': TorusTopo }

SWITCHDEF = 'default'
SWITCHES = { 'ovs': OVSSwitch,
             # The name in the Mininet tutorials
             'ovsk': OVSSwitch,
             'ovsbr' : OVSBridge,
             'lxbr': LinuxBridge,
             'default': OVSSwitch }

HOSTDEF = 'proc'
HOSTS = { 'proc': Host, 'cfs': CPULimitedHost }

CONTROLLERDEF = 'default'
CONTROLLERS = { 'ovsc': OVSController,
                'remote': RemoteController,
                'default': DefaultController,  # Note: overridden below
                'none': NullController }

LINKDEF = 'default'
LINKS = { 'default': Link,  # Note: overridden below
          'tc': TCLink,
          'ovs': OVSLink }

# TESTS dict can contain functions and/or Mininet() method names
# XXX: it would be nice if we could specify a default test, but
# this may be tricky
TESTS = { name: True
          for name in ( 'pingall', 'pingpair', 'iperf' ) }

CLI = None  # Set below if needed

# Locally defined tests
def allTest( net ):
    "Run ping and iperf tests"
    net.ping()
    net.iperf()

def iperfUdpTest( net, udpBw='10M' ):
    "Run a UDP iperf test"
    net.iperf( l4Type='UDP', udpBw=udpBw )

def nullTest( _net ):
    "Null 'test' (does nothing)"
    pass


TESTS.update( all=allTest, iperfudp=iperfUdpTest, none=nullTest,
              build=nullTest )

# Map to alternate spellings of Mininet() methods
ALTSPELLING = { 'pingall': 'pingAll', 'pingpair': 'pingPair' }

def runTests( mn, options ):
    """Run tests
       mn: Mininet object
       option: list of test optinos """
    # Split option into test name and parameters
    for option in options:
        # Multiple tests may be separated by '+' for now
        for test in option.split( '+' ):
            test, args, kwargs = splitArgs( test )
            test = ALTSPELLING.get( test.lower(), test )
            testfn = TESTS.get( test, test )
            if callable( testfn ):
                testfn( mn, *args, **kwargs )
            elif hasattr( mn, test ):
                getattr( mn, test )( *args, **kwargs )
            else:
                raise Exception( 'Test %s is unknown - please specify one of '
                                 '%s ' % ( test, TESTS.keys() ) )


def addDictOption( opts, choicesDict, default, name, **kwargs ):
    """Convenience function to add choices dicts to OptionParser.
       opts: OptionParser instance
       choicesDict: dictionary of valid choices, must include default
       default: default choice key
       name: long option name
       kwargs: additional arguments to add_option"""
    helpStr = ( '|'.join( sorted( choicesDict.keys() ) ) +
                '[,param=value...]' )
    helpList = [ '%s=%s' % ( k, v.__name__ )
                 for k, v in choicesDict.items() ]
    helpStr += ' ' + ( ' '.join( helpList ) )
    params = dict( type='string', default=default, help=helpStr )
    params.update( **kwargs )
    opts.add_option( '--' + name, **params )

def version( *_args ):
    "Print Mininet version and exit"
    output( "%s\n" % VERSION )
    exit()

def removedOption( _option, optStr, *_args ):
    "Stop at an option that 4.0 removed"
    raise Exception( removed( optStr ) )


class MininetRunner:
    "Build, setup, and run Mininet."

    lab = ''  # the lab of the run, for the cleanup of main()
    lock = None  # its lock: main() cleans up only a lab of this process

    def __init__( self ):
        "Init."
        self.options = None
        self.args = None  # May be used someday for more CLI scripts
        self.validate = None

        self.parseArgs()
        self.setup()
        self.begin()

    def custom( self, _option, _opt_str, value, _parser ):
        """Parse custom file and add params.
           option: option e.g. --custom
           opt_str: option string e.g. --custom
           value: the value the follows the option
           parser: option parser instance"""
        files = []
        if os.path.isfile( value ):
            # Accept any single file (including those with commas)
            files.append( value )
        else:
            # Accept a comma-separated list of filenames
            files += value.split(',')

        for fileName in files:
            customs = {}
            if os.path.isfile( fileName ):
                # pylint: disable=exec-used
                exec( compile( open( fileName ).read(), fileName, 'exec' ),
                      customs, customs )
                for name, val in customs.items():
                    self.setCustom( name, val )
            else:
                raise Exception( 'could not find custom file: %s' % fileName )

    def setCustom( self, name, value ):
        "Set custom parameters for MininetRunner."
        if name in ( 'topos', 'switches', 'hosts', 'controllers', 'links',
                     'tests' ):
            # Update dictionaries
            param = name.upper()
            globals()[ param ].update( value )
        elif name == 'validate':
            # Add custom validate function
            self.validate = value
        else:
            # Add or modify global variable or class
            globals()[ name ] = value

    def setNat( self, _option, opt_str, value, parser ):
        "Set NAT option(s)"
        assert self  # satisfy pylint
        parser.values.nat = True
        # first arg, first char != '-'
        if parser.rargs and parser.rargs[ 0 ][ 0 ] != '-':
            value = parser.rargs.pop( 0 )
            _, args, kwargs = splitArgs( opt_str + ',' + value )
            parser.values.nat_args = args
            parser.values.nat_kwargs = kwargs
        else:
            parser.values.nat_args = []
            parser.values.nat_kwargs = {}

    def parseArgs( self ):
        """Parse command-line args and return options object.
           returns: opts parse options dict"""

        desc = ( "The %prog utility creates Mininet network from the\n"
                 "command line. It can create parametrized topologies,\n"
                 "invoke the Mininet CLI, and run tests." )

        usage = ( '%prog [options]\n'
                  '       %prog [--lab id] [--timeout s] --detach script '
                  '[args]\n'
                  '(type %prog -h for details)' )

        opts = OptionParser( description=desc, usage=usage )
        addDictOption( opts, SWITCHES, SWITCHDEF, 'switch' )
        addDictOption( opts, HOSTS, HOSTDEF, 'host' )
        addDictOption( opts, CONTROLLERS, [], 'controller', action='append' )
        addDictOption( opts, LINKS, LINKDEF, 'link' )
        addDictOption( opts, TOPOS, TOPODEF, 'topo' )
        opts.add_option( '--clean', '-c', action='store_true',
                         default=False, help='clean and exit' )
        opts.add_option( '--lab', type='string', default='',
                         help='the id of the lab, two characters of a-z '
                         'and 0-9, so that several labs run on one machine. '
                         'With -c: clean up only this lab' )
        opts.add_option( '--all', action='store_true', default=False,
                         help='with -c: clean up all labs' )
        opts.add_option( '--cmd', type='string', default=None,
                         help="send one line of the CLI, such as 'h1 ping "
                         "-c1 h2', to the detached lab of --lab, print its "
                         "output and exit with its exit code" )
        opts.add_option( '--timeout', type='float', default=None,
                         help='with --cmd: the time limit of the line in '
                         'seconds (60). With --detach: the time limit of '
                         'the start (600)' )
        opts.add_option( '--detach', action='store_true', default=False,
                         help='start this mn, or the Python script that '
                         'follows, as the systemd unit containernet-lab-<id> '
                         'and return when the lab serves its CLI to --cmd' )
        opts.add_option( '--mcp', action='store_true', default=False,
                         help='serve the MCP tools for detached labs on stdin '
                         'and stdout, see doc/automation.md' )
        opts.add_option( '--custom', action='callback',
                         callback=self.custom,
                         type='string',
                         help='read custom classes or params from .py file(s)'
                         )
        opts.add_option( '--test', default=[], action='append',
                         dest='test', help='|'.join( TESTS.keys() ) )
        opts.add_option( '--xterms', '-x', action='store_true',
                         default=False, help='spawn xterms for each node' )
        opts.add_option( '--ipbase', '-i', type='string', default='10.0.0.0/8',
                         help='base IP address for hosts' )
        opts.add_option( '--mac', action='store_true',
                         default=False, help='automatically set host MACs' )
        opts.add_option( '--arp', action='store_true',
                         default=False, help='set all-pairs ARP entries' )
        opts.add_option( '--verbosity', '-v', type='choice',
                         choices=list( LEVELS.keys() ), default = 'info',
                         help = '|'.join( LEVELS.keys() )  )
        opts.add_option( '--listenport', type='int', default=None,
                         help='base port for passive switch listening '
                         '(6654, none in a lab with an id)' )
        opts.add_option( '--nolistenport', action='store_true',
                         default=False, help="don't use passive listening " +
                         "port")
        opts.add_option( '--pre', type='string', default=None,
                         help='CLI script to run before tests' )
        opts.add_option( '--post', type='string', default=None,
                         help='CLI script to run after tests' )
        opts.add_option( '--pin', action='store_true',
                         default=False, help="pin local hosts to CPU cores" )
        opts.add_option( '--nat', action='callback', callback=self.setNat,
                         help="[option=val...] adds a NAT to the topology that"
                         " connects Mininet hosts to the physical network."
                         " Warning: This may route any traffic on the machine"
                         " that uses Mininet's"
                         " IP subnet into the Mininet network."
                         " If you need to change"
                         " Mininet's IP subnet, see the --ipbase option." )
        opts.add_option( '--version', action='callback', callback=version,
                         help='prints the version and exits' )
        opts.add_option( '--wait', '-w', action='store_true',
                         default=False, help='wait for switches to connect' )
        opts.add_option( '--twait', '-t', action='store', type='int',
                         dest='wait',
                         help='timed wait (s) for switches to connect' )
        # The options that 4.0 removed: an error, no help text
        opts.add_option( '--cluster', '--placement', type='string',
                         action='callback', callback=removedOption,
                         help=SUPPRESS_HELP )
        opts.add_option( '--innamespace', action='callback',
                         callback=removedOption, help=SUPPRESS_HELP )

        # The options after the script of --detach are its own
        opts.disable_interspersed_args()
        self.options, self.args = opts.parse_args()
        try:
            MininetRunner.lab = checkLab( self.options.lab )
        except Exception as e:  # pylint: disable=broad-except
            opts.error( str( e ) )

        # We don't accept extra arguments after the options
        if self.args and not self.options.detach:
            opts.error( 'unexpected argument: ' + self.args[ 0 ] )

    def setup( self ):
        "Setup and validate environment."

        # set logging verbosity
        if LEVELS[self.options.verbosity] > LEVELS['output']:
            warn( '*** WARNING: selected verbosity level (%s) will hide CLI '
                    'output!\n'
                    'Please restart Mininet with -v [debug, info, output].\n'
                    % self.options.verbosity )
        lg.setLogLevel( self.options.verbosity )

    # Maybe we'll reorganize this someday...
    # pylint: disable=too-many-branches,too-many-statements,global-statement

    def begin( self ):
        "Create and run mininet."

        global CLI

        opts = self.options

        if opts.clean:
            try:
                cleanup( None if opts.all else opts.lab )
            except CleanupError as exc:
                error( '%s\n' % exc )
                exit( 1 )
            exit()

        if opts.mcp:
            mininet.mcpserver.main()
            exit()

        if opts.timeout is not None and not validTimeout( opts.timeout ):
            error( 'Invalid timeout\n' )
            exit( 125 )
        if opts.cmd is not None:
            out, code = send( opts.lab, opts.cmd, opts.timeout or 60 )
            sys.stdout.write( out )
            exit( code )

        if opts.detach:
            if opts.test:
                raise Exception( '--detach runs the CLI, not --test' )
            # The script, or this mn without --detach and its abbreviations.
            # -P: not the package mininet of the working directory.
            argv = self.args or [ '-P', '-m', 'mininet.mn' ] + [
                a for a in sys.argv[ 1: ]
                if not ( len( a ) > 2 and '--detach'.startswith( a ) ) ]
            exit( detach( opts.lab, [ sys.executable ] + argv,
                          opts.timeout or 600 ) )

        # The lock before anything that can fail. One lab without an id at
        # a time; Mininet shares the lock of an id.
        MininetRunner.lock = lockLab( opts.lab, hold=True )

        start = time.time()

        if not opts.controller:
            # Update default based on available controllers
            CONTROLLERS[ 'default' ] = findController()
            opts.controller = [ 'default' ]
            if not CONTROLLERS[ 'default' ]:
                opts.controller = [ 'none' ]
                if opts.switch == 'default':
                    info( '*** No default OpenFlow controller found '
                          'for default switch!\n' )
                    info( '*** Falling back to OVS Bridge\n' )
                    opts.switch = 'ovsbr'
                elif opts.switch not in ( 'ovsbr', 'lxbr' ):
                    # A removed or unknown switch gets its own error
                    customClass( SWITCHES, opts.switch, 'switch' )
                    raise Exception( "Could not find a default controller "
                                     "for switch %s" %
                                     opts.switch )

        topo = buildTopo( TOPOS, opts.topo )
        switch = customClass( SWITCHES, opts.switch, 'switch' )
        host = customClass( HOSTS, opts.host, 'host' )
        controller = [ customClass( CONTROLLERS, c, 'controller' )
                       for c in opts.controller ]

        link = customClass( LINKS, opts.link, 'link' )

        if self.validate:
            self.validate( opts )

        if opts.nolistenport:
            opts.listenport = None
        elif opts.listenport is None and not opts.lab:
            # A second lab would ask Open vSwitch for open ports
            opts.listenport = 6654

        tested = opts.test and opts.test != [ 'none' ]

        mn = Mininet( topo=topo,
                      switch=switch, host=host, controller=controller,
                      link=link, ipBase=opts.ipbase,
                      xterms=opts.xterms, autoSetMacs=opts.mac,
                      autoStaticArp=opts.arp, autoPinCpus=opts.pin,
                      waitConnected=False if tested else opts.wait,
                      listenPort=opts.listenport, lab=opts.lab )

        if opts.ensure_value( 'nat', False ):
            with open( '/etc/resolv.conf' ) as f:
                if 'nameserver 127.' in f.read():
                    warn( '*** Warning: loopback address in /etc/resolv.conf '
                          'may break host DNS over NAT\n')
            mn.addNAT( *opts.nat_args, **opts.nat_kwargs ).configDefault()

        # --custom files can set CLI or change mininet.cli.CLI
        CLI = mininet.cli.CLI if CLI is None else CLI

        if opts.pre:
            CLI( mn, script=opts.pre )

        mn.start()

        try:
            connected = not tested or mn.waitConnected( True if opts.wait is False else opts.wait )
            if opts.test:
                runTests( mn, opts.test )
            else:
                CLI( mn )
            if opts.post:
                CLI( mn, script=opts.post )
        finally:
            mn.stop()

        elapsed = float( time.time() - start )
        info( 'completed in %0.3f seconds\n' % elapsed )
        if not connected:
            error( 'Switches failed to connect before the test\n' )
            exit( 1 )

def main():
    try:
        MininetRunner()
        return
    except LabInUse as e:
        # The lab of the run belongs to another process: no cleanup
        error( '%s%s\n' % ( e, '' if MininetRunner.lab else
                             '. Give this lab an id with --lab' ) )
        exit( 1 )
    except KeyboardInterrupt:
        info( "\n\nKeyboard Interrupt. Shutting down and cleaning up...\n\n")
        status = 130
    except Exception:  # pylint: disable=broad-except
        # Print exception
        type_, val_, trace_ = sys.exc_info()
        errorMsg = ( "-"*80 + "\n" +
                     "Caught exception. Cleaning up...\n\n" +
                     "%s: %s\n" % ( type_.__name__, val_ ) +
                     "-"*80 + "\n" )
        error( errorMsg )
        # Print stack trace to debug log
        import traceback
        stackTrace = traceback.format_exc()
        debug( stackTrace + "\n" )
        status = 1
    if MininetRunner.lock:
        try:
            cleanup( MininetRunner.lab )
        except CleanupError as exc:
            error( '%s\n' % exc )
    exit( status )


if __name__ == "__main__":
    main()
