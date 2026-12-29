#!/bin/bash
# Print the load of this machine, a line with the UTC time every 15 s (or the seconds of
# the argument). Run it as root, else the exits of the KVM guests are missing.
# The columns of vmstat, sizes in MiB: r tasks that run or wait for a CPU, b tasks that wait
# for I/O, the CPU time in %, st of it taken by the host and gu used by guests. After them:
# the load average, the % of the last 10 s in which a task waited for CPU, memory and I/O,
# the free space, what the interface to the Internet received, the exits of KVM guests, the
# memory of the oldest QEMU with its part in pages of 2 MiB, and the counters of the kernel
# since the boot for these pages and for the search for free memory.
export LC_ALL=C TZ=UTC
interval=${1:-15}

received() { cat "/sys/class/net/$(awk '$2 == "00000000" { print $1; exit }' /proc/net/route)/statistics/rx_bytes"; }
exits() { cat /sys/kernel/debug/kvm/exits; }
# A counter falls when its guest or interface is gone.
rate() { if [ -n "$1" ] && [ -n "$2" ] && [ "$2" -ge "$1" ]; then echo $((($2 - $1) / interval / $3)); else echo -; fi; }
qemu() { awk '/^(Rss|AnonHugePages):/ { printf " %s %d", $1, $2 / 1024 }' "/proc/$(pgrep -o 'qemu-(system|kvm)')/smaps_rollup"; }
counters() { awk '/^(thp_fault_(alloc|fallback)|thp_collapse_alloc|compact_(stall|fail)|pg(scan|steal)_direct) /' ORS=' ' /proc/vmstat; }

in=$(received 2> /dev/null) kvm=$(exits 2> /dev/null)
while IFS= read -r line; do
    # Only a line of numbers is a sample.
    [[ $line == *[0-9] ]] || { echo "$line"; continue; }
    wait=
    for what in cpu memory io; do
        some=
        { read -r _ some _ < "/proc/pressure/$what"; } 2> /dev/null
        some=${some#avg10=}
        # Not each kernel has pressure information.
        wait+=" $what ${some:--}"
    done
    read -r load _ < /proc/loadavg
    in0=$in kvm0=$kvm in=$(received 2> /dev/null) kvm=$(exits 2> /dev/null) memory=$(qemu 2> /dev/null)
    echo "$line | load $load | waits$wait | / $(df -h --output=avail / | tail -n 1 | tr -d ' ') free" \
        "| in $(rate "$in0" "$in" 1024) kB/s | KVM $(rate "$kvm0" "$kvm" 1) exits/s | QEMU${memory:- -} | $(counters)"
done < <(exec vmstat -n -y -t -S M "$interval")
