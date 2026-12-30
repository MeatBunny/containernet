#!/bin/bash
# A check that hits its time limit shows the end of each text file in its work directory and loses each process that lives on: run() of test_checks.py returns exit code 124 and the known line of build.txt, copies a picture to the results directory, and kills and names a root process in another session, also when the trap of the check outlasts the grace time; a process that keeps the output of a finished check open is killed and named too; the limit counts from the last output, and a check that prints forever ends at the cap; an interrupted pytest ends its check with all processes and writes its junit file, also during a time-out; the trap of the check gets its time, also when the two TERM of timeout come apart; and a check whose pytest was killed still ends at the cap
. "$CHECKS/lib.sh"

# The mark of the root process: "sleep 328.328". The pattern [.] does not
# match the command line of sudo pkill itself.
trap "sudo pkill -KILL -f 'sleep 328[.]32[89]'" EXIT
cat > "$CHECK_DIR/slow.sh" <<'EOS'
echo "known line 28 of the build" > "$CHECK_DIR/build.txt"
printf 'binary line 28\n\0\377' > "$CHECK_DIR/disk"
echo "picture 28" > "$CHECK_DIR/screen.png"
sudo setsid -w bash -c 'trap "" TERM HUP; exec sleep 328.328' > /dev/null 2>&1 &
# Print until it runs: the limit starts after that, also on a slow machine.
until pgrep -x -f 'sleep 328[.]328' > /dev/null; do
    [ $SECONDS -lt 120 ] || { echo "the root process did not start in 120 seconds"; exit 1; }
    echo starting; sleep .2
done
sleep 60
EOS
# run <script> <limit> [<cap>]: run() of test_checks.py
run() {
    python3 -c 'import os, sys
sys.path.insert( 0, os.environ[ "CHECKS" ] )
import test_checks
out, rc = test_checks.run( sys.argv[ 1 ], int( sys.argv[ 2 ] ), os.environ, os.environ[ "CHECK_DIR" ] + "/results",
                           *map( int, sys.argv[ 3: ] ) )
print( out )
print( "exit code %d" % rc )' "$@"
}
# A script that waited for its marker in vain says so: fail with that line.
marker() { local line; ! line=$(grep -m 1 ' in 120 seconds$' <<< "$out") || fail "$line"; }
start=$SECONDS
out=$(run "$CHECK_DIR/slow.sh" 5)
left=$(pgrep -a -f 'sleep 328[.]328')
echo "the output of run() after $((SECONDS - start)) seconds:"; echo "$out"
echo "the processes with the mark after run(): ${left:-none}"
marker
[ "$(tail -n 1 <<< "$out")" = "exit code 124" ] || fail "run() did not end the script with exit code 124"
grep -q '^TIMEOUT after .*: no output for 5s$' <<< "$out" || fail "the output does not name the silence"
grep -q '^==> .*/build.txt <==$' <<< "$out" || fail "the output has no header for build.txt"
grep -q '^known line 28 of the build$' <<< "$out" || fail "the output has not the known line of build.txt"
! grep -aq '^binary line 28$' <<< "$out" || fail "the output has the content of a binary file"
grep -q '^picture 28$' "$CHECK_DIR/results/screen.png" || fail "the picture is not in the results directory"
[ -w "$CHECK_DIR/results" ] || fail "the user cannot write the new results directory"
[ -z "$left" ] || fail "a root process of the script lives on after run()"
! grep -qw 'Terminated' <<< "$out" || fail "the shell between timeout and the script prints into its output"
grep -q -E '^[0-9]+ sleep 328\.328$' <<< "$out" || fail "the output does not name the killed root process"
# timeout sends KILL 30 seconds after TERM, also to itself
sed '1i trap "sleep 60" EXIT' "$CHECK_DIR/slow.sh" > "$CHECK_DIR/trap.sh"
out=$(run "$CHECK_DIR/trap.sh" 5); left=$(pgrep -a -f 'sleep 328[.]328')
echo "the output of run() with a long trap:"; echo "$out"
marker
grep -q '^exit code 124$' <<< "$out" || fail "run() reports no time-out after the KILL of timeout"
grep -q '^known line 28 of the build$' <<< "$out" || fail "the output after the KILL has not the known line of build.txt"
[ -z "$left" ] || fail "a root process of the script lives on after the KILL: $left"
grep -q -E '^[0-9]+ sleep 328\.328$' <<< "$out" || fail "the output after the KILL does not name the killed root process"
# A successful shell can leave its output open in a child, with CHECK_TS
# through the time stamp loop of lib.sh.
echo 'sleep 328.329 &' > "$CHECK_DIR/pipe.sh"
# lib.sh takes some seconds on a slow machine: print meanwhile.
lib='{ for i in {1..120}; do echo starting; sleep 1; done; echo "lib.sh did not end in 120 seconds"; } & tick=$!; . "$CHECKS/lib.sh"; kill $tick'
echo "$lib; sleep 328.329 &" > "$CHECK_DIR/loop.sh"
for s in pipe loop; do
    start=$SECONDS
    out=$(CHECK_TS=$CHECK_DIR run "$CHECK_DIR/$s.sh" 6); left=$(pgrep -a -f 'sleep 328[.]329')
    echo "the output of run() with $s.sh after $((SECONDS - start)) seconds:"; echo "$out"
    marker
    [ "$(tail -n 1 <<< "$out")" = "exit code 124" ] && [ $((SECONDS - start)) -lt 60 ] || fail "$s.sh with inherited output escaped its deadline"
    [ -z "$left" ] || fail "the process that keeps the output of $s.sh open lives on: $left"
    grep -q -E '^[0-9]+ sleep 328\.329$' <<< "$out" || fail "the output does not name the process that kept the output of $s.sh open"
done
# Each line moves the end, also through the time stamp loop, but not past the cap.
echo "$lib"'; for i in {1..12}; do echo "line $i"; sleep 1; done' > "$CHECK_DIR/talk.sh"
out=$(CHECK_TS=$CHECK_DIR run "$CHECK_DIR/talk.sh" 6)
echo "the output of run() with a script that prints for longer than its limit:"; echo "$out"
marker
[ "$(tail -n 1 <<< "$out")" = "exit code 0" ] && grep -qx 'line 12' <<< "$out" || fail "run() ended a script that prints"
echo 'while :; do echo tick; sleep 1; done' > "$CHECK_DIR/forever.sh"
start=$SECONDS
out=$(run "$CHECK_DIR/forever.sh" 6 9)
echo "the output of run() with a script that prints forever after $((SECONDS - start)) seconds:"; echo "$out"
[ "$(tail -n 1 <<< "$out")" = "exit code 124" ] && [ $((SECONDS - start)) -ge 9 ] || fail "run() did not end the script at the cap"
grep -q '^TIMEOUT after .*: the cap of 9s$' <<< "$out" || fail "the output does not name the cap"
# An interrupted pytest: a copy of the runner with one check, which sends the INT
mkdir "$CHECK_DIR/copy" && cp "$CHECKS/test_checks.py" "$CHECKS/conftest.py" "$CHECK_DIR/copy" || fail "no copy of the runner"
{ echo 'trap "sleep .5; : > $CHECKS/trapped" EXIT'; sed '$d' "$CHECK_DIR/slow.sh"
  echo "pkill -INT -f 'junitxml=[^ ]*/int[.]xml'; sleep 60"; } > "$CHECK_DIR/copy/99-slow.sh"
start=$SECONDS
out=$(pytest -p no:cacheprovider --junitxml="$CHECK_DIR/copy/int.xml" "$CHECK_DIR/copy" 2>&1); rc=$?; left=$(pgrep -a -f 'sleep 328[.]328')
echo "an interrupted pytest: exit code $rc after $((SECONDS - start)) seconds:"; tail -n 3 <<< "$out"
marker
[ $rc = 2 ] && [ -s "$CHECK_DIR/copy/int.xml" ] || fail "the interrupted pytest wrote no junit file"
[ -z "$left" ] || fail "a process of the check lives on after the interrupt: $left"
[ -e "$CHECK_DIR/copy/trapped" ] || fail "the interrupt did not wait for the trap of the check"
# An interrupt while the runner already ends the check: KILL comes 5 seconds later, not 30
cat > "$CHECK_DIR/late.sh" <<EOS
trap 'date +%s > "$CHECK_DIR/late"; pkill -INT -f "test_checks.*/late[.]sh"; sleep 60' EXIT
sleep 60
EOS
run "$CHECK_DIR/late.sh" 5 > "$CHECK_DIR/late.out" 2>&1; rc=$?; took=$(($(date +%s) - $(cat "$CHECK_DIR/late")))
echo "an interrupt during a time-out: exit code $rc, $took seconds after it"
[ $rc = 130 ] && [ $took -lt 20 ] || fail "an interrupt during a time-out did not shorten the grace time"
# timeout sends TERM to its command and then to the group. On a busy machine, the second one comes later.
mkdir "$CHECK_DIR/bin" && cat > "$CHECK_DIR/bin/timeout" <<'EOS' && chmod +x "$CHECK_DIR/bin/timeout"
#!/usr/bin/env python3
import os, signal, subprocess, sys, time
def stop( *_args ):
    signal.signal( signal.SIGTERM, signal.SIG_IGN )
    os.kill( child.pid, signal.SIGTERM )
    time.sleep( 1 )
    os.killpg( 0, signal.SIGTERM )
os.setpgid( 0, 0 )
child = subprocess.Popen( sys.argv[ 4: ] )
signal.signal( signal.SIGTERM, stop )
open( os.path.dirname( __file__ ) + '/ready', 'w' ).close()
sys.exit( child.wait() )
EOS
cat > "$CHECK_DIR/twice.sh" <<EOS
until [ -e "$CHECK_DIR/bin/ready" ]; do
    [ \$SECONDS -lt 120 ] || { echo "the stand-in for timeout was not ready in 120 seconds"; exit 1; }
    echo starting; sleep .2
done
trap 'sleep 3; echo the end of the trap' EXIT
sleep 60
EOS
out=$(PATH="$CHECK_DIR/bin:$PATH" run "$CHECK_DIR/twice.sh" 5)
echo "the output of run() with a pause between the two TERM of timeout:"; echo "$out"
marker
grep -qx 'the end of the trap' <<< "$out" || fail "the second TERM of timeout ended the trap of the check"
# The timeout of Ubuntu 26.04 sends its KILL only to its command, the shell that waits for the check.
printf 'kill -KILL $PPID\nsleep 3\necho the check runs on\n' > "$CHECK_DIR/parent.sh"
out=$(run "$CHECK_DIR/parent.sh" 30)
echo "the output of run() with a KILL only to the command of timeout:"; echo "$out"
grep -qx 'exit code 137' <<< "$out" && ! grep -qx 'the check runs on' <<< "$out" || fail "a KILL to the command of timeout did not end the check"
# A killed runner: timeout ends the check at the cap
cat > "$CHECK_DIR/alone.sh" <<'EOS'
rmdir "$CHECK_DIR"
sleep 328.329 &
until pgrep -x -f 'sleep 328[.]329' > /dev/null; do sleep .2; done
pkill -KILL -f 'test_checks.*/alone[.]sh'
wait
EOS
run "$CHECK_DIR/alone.sh" 60 12; rc=$?; left=$(pgrep -a -f 'sleep 328[.]329')
echo "a killed runner: exit code $rc, the check runs on: ${left:-none}"
[ $rc != 0 ] || fail "the process of alone.sh did not start before the cap of 12 seconds"
[ $rc = 137 ] && [ -n "$left" ] || fail "the check did not outlive its runner"
for _ in {1..30}; do left=$(pgrep -a -f 'sleep 328[.]329') || break; sleep 1; done
[ -z "$left" ] || fail "a check without its runner lives on after the cap: $left"
pass "a check at its time limit shows the end of its work files and loses the processes that live on, also after a KILL and with inherited output, a check that prints passes its limit and ends at the cap, an interrupted or killed pytest leaves no check behind"
