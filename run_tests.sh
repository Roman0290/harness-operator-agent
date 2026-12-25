#!/bin/sh
# Every test, in independent parts, at most 6 at a time. The slow file is dealt out over 4 parts.
# Test databases live in memory, each part in its own folder: the same code runs, without waiting for the disk.
cd "$(dirname "$0")" || exit 1
[ -w /dev/shm ] && export TMPDIR=/dev/shm
out=$(mktemp -d); export out
{
  ls tests/test_*.py | grep -v test_market_week
  .venv/bin/python -m pytest -q --collect-only -p no:cacheprovider tests/test_market_week.py | grep '::' |
    awk '{part[NR % 4] = part[NR % 4] " " $0} END {for (i in part) print part[i]}'
} > "$out/parts"
i=0
while read -r part; do i=$((i + 1)); printf '%s\n' "$part" > "$out/part$i"; done < "$out/parts"
ls "$out"/part[0-9]* | xargs -P 6 -I{} sh -c '.venv/bin/python -m pytest -q -p no:cacheprovider --basetemp="$1.tmp" $(cat "$1") > "$1.log" 2>&1 || echo "FAILED PART: $(cat "$1")" >> "$1.log"' _ {}
grep -hE "passed|failed|FAILED|Error|^E " "$out"/*.log | head -60
! grep -q "FAILED PART" "$out"/*.log; code=$?
rm -rf "$out"; exit $code
