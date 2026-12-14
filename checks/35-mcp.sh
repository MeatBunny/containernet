#!/bin/bash
# mn --mcp: an MCP client of the SDK starts the server with the command of the docs, over the current protocol and over the initialize handshake of the older revisions; it lists the five tools, and lab_list, lab_cmd and lab_state of a detached lab give the replies of mn --cmd; lab_stop ends the lab and leaves nothing
. "$CHECKS/lib.sh"
finish() { sudo systemctl stop containernet-lab-ab 2> /dev/null; clean_mn; }
trap finish EXIT
docs=( "$D/README-beta.md" "$D/doc/automation.md" )
bad=()
python3 -c 'import mcp' 2> /dev/null || fail 'the venv has no MCP SDK: pip install ".[test]" installs it'
srv='sudo venv/bin/mn --mcp'
grep -Fq -- "$srv" "${docs[@]}" || bad+=( "the docs have no line: $srv" )

echo "== start the lab ab"
need "the start of the lab ab" sudo venv/bin/mn --lab ab --topo single,2 --detach
ref_out=$(sudo venv/bin/mn --lab ab --cmd 'h1 echo hi'); ref_rc=$?
sudo venv/bin/mn --lab ab --cmd 'h1 false' > /dev/null; false_rc=$?
ref_nodes=$(sudo venv/bin/mn --lab ab --cmd state | python3 -c 'import json, sys; print( " ".join( sorted( json.load( sys.stdin )[ "nodes" ] ) ) )')
echo "  mn --cmd: h1 echo hi: '$ref_out' exit code $ref_rc, h1 false: exit code $false_rc, the nodes in the state: $ref_nodes"

# The client prints one line for each result: <mode> <name> <value as JSON>
cat > "$CHECK_DIR/client.py" << 'EOF'
import asyncio, json, shlex, sys
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

async def main( cmd, mode ):
    server = StdioServerParameters( command=cmd[ 0 ], args=cmd[ 1: ] )
    async with Client( server, mode=mode ) as client:
        async def call( name, tool, **args ):
            r = await client.call_tool( tool, args )
            value = r.content[ 0 ].text if r.is_error else r.structured_content
            print( mode, name, json.dumps( value ) )
        tools = ( await client.list_tools() ).tools
        print( mode, 'tools', json.dumps( sorted( t.name for t in tools ) ) )
        await call( 'list', 'lab_list' )
        await call( 'echo', 'lab_cmd', lab='ab', line='h1 echo hi' )
        await call( 'false', 'lab_cmd', lab='ab', line='h1 false' )
        await call( 'state', 'lab_state', lab='ab' )

asyncio.run( main( shlex.split( sys.argv[ 1 ] ), sys.argv[ 2 ] ) )
EOF
# get <mode> <name> <Python expression of v>: a value of a result of the client
get() { python3 -c 'import json, sys; v = json.loads( sys.argv[ 2 ] ); print( eval( sys.argv[ 3 ] ) )' "$1" "$(sed -n "s/^$1 $2 //p" "$CHECK_DIR/out.txt")" "$3" 2>&1; }
: > "$CHECK_DIR/out.txt"
for mode in auto legacy; do
    echo "== an MCP client, mode $mode"
    timeout 60 python3 "$CHECK_DIR/client.py" "$srv" $mode >> "$CHECK_DIR/out.txt" 2> "$CHECK_DIR/err.txt"; rc=$?
    grep "^$mode " "$CHECK_DIR/out.txt" | cut -c 1-150 | sed 's/^/  /'
    [ "$rc" = 0 ] || { tail -n 5 "$CHECK_DIR/err.txt"; bad+=( "the client of mode $mode: exit code $rc" ); continue; }
    o=$(get $mode tools '" ".join( v )')
    [ "$o" = 'lab_cmd lab_list lab_start lab_state lab_stop' ] || bad+=( "$mode: the tools are $o" )
    o=$(get $mode list '"ab" in v[ "result" ]')
    [ "$o" = True ] || bad+=( "$mode: lab_list does not name the lab ab: $o" )
    o=$(get $mode echo 'repr( ( v[ "output" ], v[ "exit" ] ) )')
    [ "$o" = "$(python3 -c 'import sys; print( repr( ( sys.argv[ 1 ] + "\n", int( sys.argv[ 2 ] ) ) ) )' "$ref_out" $ref_rc)" ] || bad+=( "$mode: lab_cmd h1 echo hi gave $o, not the reply of mn --cmd" )
    o=$(get $mode false 'v[ "exit" ]')
    [ "$o" = "$false_rc" ] && [ "$o" = 1 ] || bad+=( "$mode: lab_cmd h1 false gave the exit code $o, mn --cmd $false_rc" )
    o=$(get $mode state '" ".join( sorted( v[ "nodes" ] ) )')
    [ "$o" = "$ref_nodes" ] && [ "$o" = 'c0 h1 h2 s1' ] || bad+=( "$mode: lab_state has the nodes $o, mn --cmd state $ref_nodes" )
done
! grep -v -E '^(auto|legacy) ' "$CHECK_DIR/out.txt" | grep -q . || bad+=( "the client printed other lines" )

echo "== lab_stop"
o=$(timeout 60 python3 - "$srv" << 'EOF' 2>&1
import asyncio, shlex, sys
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
async def main( cmd ):
    async with Client( StdioServerParameters( command=cmd[ 0 ], args=cmd[ 1: ] ) ) as client:
        print( ( await client.call_tool( 'lab_stop', { 'lab': 'ab' } ) ).structured_content[ 'exit' ] )
asyncio.run( main( shlex.split( sys.argv[ 1 ] ) ) )
EOF
)
echo "  the exit code of the stop: $o"
[ "$o" = 0 ] || bad+=( "lab_stop: $o" )
st=$(systemctl is-active containernet-lab-ab); echo "  the unit: $st"
[ "$st" = inactive ] || bad+=( "the unit of the lab ab is $st after lab_stop" )
l=$(root python3 -c 'from mininet.clean import labs; print( " ".join( labs() ) )')
echo "  labs with marks on the machine: ${l:-none}"
! grep -qw ab <<< "$l" || bad+=( "objects of the lab ab left after lab_stop" )
! sudo test -e /run/containernet/lab-ab.sock || bad+=( "the socket of the lab ab is left after lab_stop" )

for b in "${bad[@]}"; do echo "BAD: $b"; done
[ ${#bad[@]} = 0 ] || fail "${#bad[@]} faults (BAD lines above)"
pass "an MCP client of the SDK started mn --mcp with the command of the docs, over the current protocol and the initialize handshake, listed the five tools, got the replies of mn --cmd from lab_cmd and lab_state, and lab_stop ended the lab and left nothing"
