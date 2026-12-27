#!/bin/bash
# A check that hits its time limit shows the end of each text file in its work directory and loses each process that lives on: run() of test_checks.py returns exit code 124 and the known line of build.txt, copies a picture to the results directory, and kills and names a root process in another session, also when the trap of the check outlasts the grace time and timeout kills itself; a process that keeps the output of a finished check open is killed and named too
. "$CHECKS/lib.sh"

# The mark of the root process: "sleep 328.328". The pattern [.] does not
# match the command line of sudo pkill itself.
trap "sudo pkill -KILL -f 'sleep 328[.]32[89]'" EXIT
cat > "$CHECK_DIR/slow.sh" <<'EOS'
echo "known line 28 of the build" > "$CHECK_DIR/build.txt"
printf 'binary line 28\n\0\377' > "$CHECK_DIR/disk"
echo "picture 28" > "$CHECK_DIR/screen.png"
sudo setsid -w bash -c 'trap "" TERM HUP; exec sleep 328.328' > /dev/null 2>&1 &
sleep 60
EOS
# run <script> <time limit>: run() of test_checks.py
run() {
    python3 -c 'import os, sys
sys.path.insert( 0, os.environ[ "CHECKS" ] )
import test_checks
out, rc = test_checks.run( sys.argv[ 1 ], int( sys.argv[ 2 ] ), os.environ, os.environ[ "CHECK_DIR" ] + "/results" )
print( out )
print( "exit code %d" % rc )' "$@"
}
start=$SECONDS
out=$(run "$CHECK_DIR/slow.sh" 2)
left=$(pgrep -a -f 'sleep 328[.]328')
echo "the output of run() after $((SECONDS - start)) seconds:"; echo "$out"
echo "the processes with the mark after run(): ${left:-none}"
[ "$(tail -n 1 <<< "$out")" = "exit code 124" ] || fail "run() did not end the script with exit code 124"
grep -q '^==> .*/build.txt <==$' <<< "$out" || fail "the output has no header for build.txt"
grep -q '^known line 28 of the build$' <<< "$out" || fail "the output has not the known line of build.txt"
! grep -aq '^binary line 28$' <<< "$out" || fail "the output has the content of a binary file"
grep -q '^picture 28$' "$CHECK_DIR/results/screen.png" || fail "the picture is not in the results directory"
[ -w "$CHECK_DIR/results" ] || fail "the user cannot write the new results directory"
[ -z "$left" ] || fail "a root process of the script lives on after run()"
grep -q -E '^[0-9]+ sleep 328\.328$' <<< "$out" || fail "the output does not name the killed root process"
# timeout sends KILL 30 seconds after TERM, also to itself
sed '1i trap "sleep 60" EXIT' "$CHECK_DIR/slow.sh" > "$CHECK_DIR/trap.sh"
out=$(run "$CHECK_DIR/trap.sh" 2); left=$(pgrep -a -f 'sleep 328[.]328')
echo "the output of run() with a long trap:"; echo "$out"
grep -q -E '^exit code (124|137)$' <<< "$out" || fail "run() reports no time-out after the KILL of timeout"
grep -q '^known line 28 of the build$' <<< "$out" || fail "the output after the KILL has not the known line of build.txt"
[ -z "$left" ] || fail "a root process of the script lives on after the KILL: $left"
grep -q -E '^[0-9]+ sleep 328\.328$' <<< "$out" || fail "the output after the KILL does not name the killed root process"
# A successful shell can leave its output open in a child, with CHECK_TS
# through the time stamp loop of lib.sh.
echo 'sleep 328.329 &' > "$CHECK_DIR/pipe.sh"
echo '. "$CHECKS/lib.sh"; sleep 328.329 &' > "$CHECK_DIR/loop.sh"
for s in pipe loop; do
    start=$SECONDS
    out=$(CHECK_TS=$CHECK_DIR run "$CHECK_DIR/$s.sh" 5); left=$(pgrep -a -f 'sleep 328[.]329')
    echo "the output of run() with $s.sh after $((SECONDS - start)) seconds:"; echo "$out"
    [ "$(tail -n 1 <<< "$out")" = "exit code 124" ] && [ $((SECONDS - start)) -lt 12 ] || fail "$s.sh with inherited output escaped its deadline"
    [ -z "$left" ] || fail "the process that keeps the output of $s.sh open lives on: $left"
    grep -q -E '^[0-9]+ sleep 328\.329$' <<< "$out" || fail "the output does not name the process that kept the output of $s.sh open"
done
pass "a check at its time limit shows the end of its work files and loses the processes that live on, also after a KILL and with inherited output"
