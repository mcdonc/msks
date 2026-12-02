#!/run/current-system/sw/bin/bash

set -u
A="/etc/nestbench/archive.tar"
# elapsed <start> -> seconds with one decimal
el() { python3 -c 'import sys; print(round(float(sys.argv[1]) - float(sys.argv[2]), 1))' "$2" "$1"; }
run() {
  # run <label> <cmd...>: time the command, print "<label> <secs>s <first-output-token>"
  local label=$1
  shift
  local s e out
  s=$(date +%s.%N)
  out=$("$@" 2>&1 | tail -1)
  e=$(date +%s.%N)
  printf '%-18s %6ss  %s\n' "$label" "$(el "$s" "$e")" "$(echo "$out" | cut -c1-60)"
}

cp "$A" /tmp/local.bin
sync
echo "sha of both paths (must match): share=$(sha256sum "$A" | cut -c1-12) disk=$(sha256sum /tmp/local.bin | cut -c1-12)"
# Warm both once so cold/warm does not confound the comparison.
sha256sum "$A" /tmp/local.bin >/dev/null

for n in 1 2 3; do
  run "hash-share-$n" sha256sum "$A"
  run "hash-disk-$n" sha256sum /tmp/local.bin
  run "read-share-dd-$n" dd if="$A" of=/dev/null bs=1M
  run "read-disk-dd-$n" dd if=/tmp/local.bin of=/dev/null bs=1M
done

# Pure CPU, same bytes: read the file into the process's own memory
# once (untimed), then hash from memory (timed). No page cache, no
# IO, no drop_caches.
python3 - "$A" <<'PY'
import hashlib, sys, time
b = open(sys.argv[1], "rb").read()
h = hashlib.sha256()
t = time.time()
for i in range(0, len(b), 1 << 20):
    h.update(b[i:i + (1 << 20)])
print("%-18s %6.1fs  %s" % ("hash-cpu-memory", time.time() - t, h.hexdigest()[:12]))
t = time.time()
s = 0
for i in range(30_000_000):
    s += i * i
print("%-18s %6.1fs  %d" % ("spin-cpu", time.time() - t, s % 7))
PY

# The import's own write path: copy the archive to the disk and back
# (shutil.copy2 is what imagestore's import does), timed alone.
run "copy-archive-to-disk" cp "$A" /tmp/local2.bin
sync
run "copy-archive-back" cp /tmp/local2.bin /tmp/local3.bin
rm -f /tmp/local2.bin /tmp/local3.bin

# Sync-write latency: a 4 KiB write + fsync, 200 times, on the VM
# disk. This is the shape of a booting systemd (thousands of small
# flushed writes) and of an import's staging swaps — the number that
# bandwidth hides. Also the same on /dev/shm as the zero-IO control.
for target in /tmp/syncprobe /dev/shm/syncprobe; do
  python3 - "$target" <<'PY'
import os, sys, time
p = sys.argv[1]
f = open(p, "wb")
t = time.time()
n = 200
for i in range(n):
    f.write(b"x" * 4096)
    f.flush()
    os.fsync(f.fileno())
d = time.time() - t
f.close()
os.unlink(p)
print("%-18s %6.1fs  %.2f ms per write+fsync" % ("sync-" + ("disk" if "/dev/shm" not in p else "ram"), d, d / n * 1000))
PY
done

echo "nproc=$(nproc) model=$(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | xargs)"
# run marker: pre-slog-dataset 1796200172
