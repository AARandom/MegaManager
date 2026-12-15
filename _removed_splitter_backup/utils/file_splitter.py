"""Split very large files into fixed-size parts, and write the "join" helper files that let
anyone put the parts back together without installing anything.

Design (see the handoff notes, section 9):
  * The original file is only ever opened read-only.
  * One read pass (scan_file) computes the SHA-256 of the whole file and of every part. Part n is
    always the bytes [(n-1)*P, min(n*P, size)), so any part can be regenerated later, and if a
    regenerated part hashes differently the source changed and we stop (SourceChangedError).
  * Parts are written just in time into a staging folder (write_part), hash-checked while they
    are written, and removed by the caller once MEGA confirms the upload.
  * Each split file gets one join helper per operating system (Windows .cmd, macOS .command,
    Linux/other .sh). The helper has the part list, sizes and checksums built in, so a person only
    has to put it next to the downloaded parts and double-click it. It checks every part while
    joining, checks the final file, and never overwrites or deletes anything of the user's.

This module has no third-party dependencies and does not touch the database.
"""
import hashlib
import os
import re
import shutil

MiB = 1024 * 1024
GiB = 1024 * MiB

PART_SIZE = 9728 * MiB          # 9.5 GiB: two parts fit one 20 GB free account
SPLIT_THRESHOLD = 20 * GiB      # only files larger than this are split
CHUNK = 8 * MiB
FORMAT_VERSION = 1


class SplitError(Exception):
    """Anything that stops a split; the message is safe to show to the user."""


class SourceChangedError(SplitError):
    """The original file changed (size, modified time or content) while we were working."""


class Cancelled(SplitError):
    pass


# --------------------------------------------------------------------------- planning

def needs_split(size, threshold=SPLIT_THRESHOLD):
    return int(size) > int(threshold)


def plan_parts(size, part_size=PART_SIZE):
    """[{no, offset, size}] with 1-based part numbers; every part is part_size except the last."""
    size, part_size = int(size), int(part_size)
    if size <= 0:
        raise SplitError("cannot split an empty file")
    if part_size <= 0:
        raise SplitError("part size must be positive")
    plans, offset, no = [], 0, 1
    while offset < size:
        n = min(part_size, size - offset)
        plans.append({"no": no, "offset": offset, "size": n})
        offset += n
        no += 1
    return plans


def part_name(name, no, count=None):
    width = max(3, len(str(count or no)))
    return "%s.part%0*d" % (name, width, no)


def fingerprint(path):
    st = os.stat(path)
    return (st.st_size, st.st_mtime_ns)


def find_split_candidates(folder, threshold=SPLIT_THRESHOLD):
    """[(relative path with forward slashes, size)] of files in folder larger than threshold."""
    found = []
    folder = os.path.abspath(folder)
    for root, _dirs, files in os.walk(folder):
        for fn in files:
            full = os.path.join(root, fn)
            try:
                size = os.stat(full).st_size
            except OSError:
                continue
            if size > threshold:
                found.append((os.path.relpath(full, folder).replace(os.sep, "/"), size))
    found.sort()
    return found


# --------------------------------------------------------------------------- hashing / splitting

def scan_file(path, part_size=PART_SIZE, progress=None, cancel=None):
    """Read the file once and return its size, mtime, whole-file SHA-256 and per-part SHA-256.

    progress(done_bytes, total_bytes) and cancel() -> bool are optional callbacks.
    """
    fp0 = fingerprint(path)
    size = fp0[0]
    plans = plan_parts(size, part_size)
    whole = hashlib.sha256()
    parts, done = [], 0
    with open(path, "rb") as f:
        for p in plans:
            h = hashlib.sha256()
            left = p["size"]
            while left:
                if cancel and cancel():
                    raise Cancelled("cancelled")
                b = f.read(min(CHUNK, left))
                if not b:
                    raise SourceChangedError("the file got shorter while it was being read")
                h.update(b)
                whole.update(b)
                left -= len(b)
                done += len(b)
                if progress:
                    progress(done, size)
            parts.append(dict(p, sha256=h.hexdigest()))
        if f.read(1):
            raise SourceChangedError("the file grew while it was being read")
    if fingerprint(path) != fp0:
        raise SourceChangedError("the file was modified while it was being read")
    return {"size": size, "mtime_ns": fp0[1], "sha256": whole.hexdigest(),
            "part_size": int(part_size), "parts": parts}


def verify_part_file(path, part, cancel=None):
    """True when path exists, has the part's size and the part's SHA-256."""
    try:
        if os.path.getsize(path) != part["size"]:
            return False
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                if cancel and cancel():
                    raise Cancelled("cancelled")
                b = f.read(CHUNK)
                if not b:
                    break
                h.update(b)
        return h.hexdigest() == part["sha256"]
    except OSError:
        return False


def write_part(src, part, dest_dir, dest_name, expected_fp=None, progress=None, cancel=None,
               reuse=True):
    """Copy one part of src into dest_dir/dest_name and return that path.

    The copy is hash-checked while it is written; a difference means the source changed
    (SourceChangedError). It is written to a .tmp name and renamed when complete, so a leftover
    file with the final name is always a whole, verified part. A leftover verified part is reused.
    """
    os.makedirs(dest_dir, exist_ok=True)
    final = os.path.join(dest_dir, dest_name)
    tmp = final + ".tmp"
    if reuse and os.path.exists(final) and verify_part_file(final, part, cancel):
        return final
    try:
        free = shutil.disk_usage(dest_dir).free
        if free < part["size"] + 64 * MiB:
            raise SplitError("not enough free disk space in %s for a %.2f GiB part (%.2f GiB free)"
                             % (dest_dir, part["size"] / GiB, free / GiB))
    except OSError:
        pass  # cannot tell; the write itself will fail loudly if the disk is full
    if expected_fp is not None and fingerprint(src) != tuple(expected_fp):
        raise SourceChangedError("the original file changed since it was scanned")
    h = hashlib.sha256()
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            fi.seek(part["offset"])
            left, done = part["size"], 0
            while left:
                if cancel and cancel():
                    raise Cancelled("cancelled")
                b = fi.read(min(CHUNK, left))
                if not b:
                    raise SourceChangedError("the original file got shorter")
                fo.write(b)
                h.update(b)
                left -= len(b)
                done += len(b)
                if progress:
                    progress(done, part["size"])
            fo.flush()
            os.fsync(fo.fileno())
        if h.hexdigest() != part["sha256"]:
            raise SourceChangedError("part %d no longer matches the scan; the original file changed"
                                     % part["no"])
        if expected_fp is not None and fingerprint(src) != tuple(expected_fp):
            raise SourceChangedError("the original file changed while part %d was written" % part["no"])
        os.replace(tmp, final)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return final


def remove_staged(path):
    """Delete a staged part (and a half-written .tmp of it). Only ever call this on staging files."""
    for p in (path, path + ".tmp"):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------- manifest

_BAD_NAME = re.compile(r'[\x00-\x1f|"]')


def validate_name(name):
    if not name or _BAD_NAME.search(name) or "/" in name or "\\" in name:
        raise SplitError("the file name %r has characters the join file cannot carry (| \" / \\ or "
                         "control characters). Rename the file and try again." % name)


def build_manifest(name, scan):
    """Plain dict describing one split file; everything the join files need."""
    validate_name(name)
    count = len(scan["parts"])
    parts = []
    for p in scan["parts"]:
        parts.append({"no": p["no"], "name": part_name(name, p["no"], count),
                      "size": p["size"], "sha256": p["sha256"]})
    if sum(p["size"] for p in parts) != scan["size"]:
        raise SplitError("part sizes do not add up to the file size")
    return {"format": FORMAT_VERSION, "name": name, "size": scan["size"],
            "sha256": scan["sha256"], "part_size": scan["part_size"], "parts": parts}


def manifest_data_text(m):
    """The block embedded at the end of every join file (one value per line, '|' separated)."""
    lines = ["FORMAT|%d" % m["format"], "NAME|%s" % m["name"], "SIZE|%d" % m["size"],
             "SHA256|%s" % m["sha256"], "COUNT|%d" % len(m["parts"])]
    for p in m["parts"]:
        lines.append("P|%d|%s|%d|%s" % (p["no"], p["name"], p["size"], p["sha256"]))
    return "\n".join(lines) + "\n"


def join_file_names(name):
    return {"cmd": name + ".JOIN.cmd", "command": name + ".JOIN.command", "sh": name + ".JOIN.sh"}


# --------------------------------------------------------------------------- join files

_ASCII_SAFE = re.compile(r"[^A-Za-z0-9 ._()\-]")


def _ascii(text, repl="?"):
    return _ASCII_SAFE.sub(repl, text)


_SH_TEMPLATE = r'''#!/usr/bin/env bash
# =====================================================================================
#  JOIN HELPER for: @@NAME@@
#
#  This file puts the downloaded parts of the file above back together.
#  1. Download ALL the ".part" files into one folder, and put this file in the same folder.
#  2. Run it:   macOS: double-click the .command version.   Linux / other: bash "<this file>"
#     (If a download removed the "executable" flag, open Terminal and type:  bash <drag this file in>)
#  It checks every part, joins them in order, checks the final file, and never overwrites or
#  deletes anything. The joined file appears next to the parts.
#  Plain alternative, no script needed:   cat "@@NAME@@".part* > "@@NAME@@"
# =====================================================================================
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi
set -u
set -o pipefail

SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
HERE="$(dirname "$SELF")"
PAUSE=0
case "$SELF" in *.command) PAUSE=1 ;; esac
TMP=""

cleanup() { if [ -n "$TMP" ] && [ -e "$TMP" ]; then rm -f "$TMP"; fi; }
finish() {
  cleanup
  if [ "$PAUSE" = 1 ]; then echo; read -r -n 1 -s -p "Press any key to close this window... " _ || true; echo; fi
  exit "$1"
}
trap 'echo; echo "Cancelled. Nothing else was changed."; finish 130' INT TERM
die() { echo; echo "PROBLEM: $1"; echo; finish 1; }

cd "$HERE" || die "cannot open the folder $HERE"

NAME=""; TOTAL=0; WHOLE=""; COUNT=0
PNAME=(); PSIZE=(); PSHA=()
DATA="$(sed -n '/^#__DATA__$/,$p' "$SELF" | tail -n +2 | tr -d '\r')"
while IFS='|' read -r tag a b c d; do
  case "$tag" in
    NAME) NAME="$a" ;;
    SIZE) TOTAL="$a" ;;
    SHA256) WHOLE="$a" ;;
    COUNT) COUNT="$a" ;;
    P) PNAME[$a]="$b"; PSIZE[$a]="$c"; PSHA[$a]="$d" ;;
  esac
done <<EOF
$DATA
EOF
[ -n "$NAME" ] && [ "$COUNT" -gt 0 ] 2>/dev/null || die "this join file is damaged. Download it again."

if command -v sha256sum >/dev/null 2>&1; then HASHCMD="sha256sum"
elif command -v shasum >/dev/null 2>&1; then HASHCMD="shasum -a 256"
elif command -v openssl >/dev/null 2>&1; then HASHCMD="openssl dgst -sha256 -r"
else HASHCMD=""; fi
fsize() { wc -c < "$1" | tr -d ' '; }

echo "Joining: $NAME"
echo "Folder : $HERE"
echo "Parts  : $COUNT"
[ -z "$HASHCMD" ] && echo "(No checksum tool found: sizes will be checked but not checksums.)"
echo

# 1. every part present with the right size?
problems=0
i=1
while [ "$i" -le "$COUNT" ]; do
  f="${PNAME[$i]:-}"
  [ -n "$f" ] || die "this join file is damaged (part $i is missing from its list). Download it again."
  if [ ! -f "$f" ]; then
    echo "  MISSING    : $f"; problems=$((problems+1))
  else
    s="$(fsize "$f")"
    if [ "$s" != "${PSIZE[$i]}" ]; then
      echo "  WRONG SIZE : $f is $s bytes, should be ${PSIZE[$i]} (probably an unfinished download)"
      problems=$((problems+1))
    fi
  fi
  i=$((i+1))
done
[ "$problems" -eq 0 ] || die "$problems part(s) are missing or incomplete. Download them again into this same folder, then run this again."

# 2. enough room?
avail_kb="$(df -Pk . 2>/dev/null | awk 'NR==2 {print $4}')"
case "$avail_kb" in
  ''|*[!0-9]*) ;;
  *) if [ "$avail_kb" -lt $(( (TOTAL + 1023) / 1024 )) ]; then
       die "not enough free space here. The joined file needs $(( TOTAL / 1048576 )) MB free (you have $(( avail_kb / 1024 )) MB)."
     fi ;;
esac

# 3. pick a name that does not exist (never overwrite)
base="$NAME"; ext=""
case "$NAME" in
  ?*.*) base="${NAME%.*}"; ext=".${NAME##*.}" ;;
esac
OUT="$NAME"; n=0
while [ -e "$OUT" ]; do
  n=$((n+1))
  if [ "$n" -eq 1 ]; then OUT="$base (joined)$ext"; else OUT="$base (joined $n)$ext"; fi
done
[ "$OUT" != "$NAME" ] && echo "\"$NAME\" already exists here, so the result will be saved as \"$OUT\"." && echo

# 4. join, checking each part as it goes
TMP="$OUT.joining"
rm -f "$TMP"
: > "$TMP" || die "cannot create files in this folder."
cum=0
i=1
while [ "$i" -le "$COUNT" ]; do
  f="${PNAME[$i]}"
  printf "Part %s of %s ... " "$i" "$COUNT"
  if [ -n "$HASHCMD" ]; then
    got="$(cat "$f" | tee -a "$TMP" | $HASHCMD | cut -d' ' -f1)"
  else
    got=""; cat "$f" >> "$TMP"
  fi
  cum=$((cum + PSIZE[i]))
  actual="$(fsize "$TMP")"
  if [ "$actual" != "$cum" ]; then
    echo "failed"; die "writing stopped early (is the disk full?). Nothing was kept."
  fi
  if [ -n "$HASHCMD" ] && [ "$got" != "${PSHA[$i]}" ]; then
    echo "DAMAGED"; die "part $i ($f) is damaged. Download that one part again from MEGA, then run this again. Nothing was kept."
  fi
  echo "ok"
  i=$((i+1))
done

# 5. check the whole file
if [ "$(fsize "$TMP")" != "$TOTAL" ]; then die "the joined file has the wrong size. Nothing was kept."; fi
if [ -n "$HASHCMD" ]; then
  printf "Final check ... "
  got="$($HASHCMD < "$TMP" | cut -d' ' -f1)"
  if [ "$got" != "$WHOLE" ]; then echo "FAILED"; die "the joined file does not match the original. Nothing was kept."; fi
  echo "ok"
fi

mv "$TMP" "$OUT" || die "could not save the joined file."
TMP=""
echo
echo "DONE. Your file is here:"
echo "  $HERE/$OUT"
echo "The part files and this helper were not touched; delete them yourself if you want the space back."
finish 0
exit 0
#__DATA__
'''

_CMD_TEMPLATE = r'''@echo off
setlocal EnableExtensions
title Join @@TITLE@@
set "SELF=%~f0"
where powershell >nul 2>nul
if errorlevel 1 goto nops
powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$t=[IO.File]::ReadAllText($env:SELF,[Text.Encoding]::UTF8); $a=$t.IndexOf('#'+'__PS__'); $b=$t.IndexOf('#'+'__DATA__'); & ([ScriptBlock]::Create($t.Substring($a,$b-$a))) $t"
set "RC=%errorlevel%"
echo.
pause
exit /b %RC%

:nops
echo.
echo This computer has no Windows PowerShell, so the automatic check cannot run.
echo You can still join the parts by hand: put all the .part files in this folder,
echo open a Command Prompt in it and run this one line:
echo.
echo   @@FALLBACK@@
echo.
pause
exit /b 1
#__PS__
param([string]$Raw)
$ErrorActionPreference = 'Stop'
$problem = $null
$fs = $null; $src = $null; $tmp = $null; $ok = $false
function Say([string]$m, [string]$c) {
  if ($c) { Write-Host $m -ForegroundColor $c } else { Write-Host $m }
}
try {
  # ---- read the part list that is built into this file
  $mk = '#' + '__DATA__'
  $k = $Raw.IndexOf($mk)
  if ($k -lt 0) { throw 'This join file is damaged. Download it again.' }
  $name = $null; $total = [int64]0; $whole = $null; $count = 0
  $parts = @()
  foreach ($ln in ($Raw.Substring($k) -split "`r?`n")) {
    if ($ln -eq '' -or $ln.StartsWith('#')) { }
    else {
      $f = $ln.Split('|')
      if ($f[0] -eq 'NAME') { $name = $f[1] }
      elseif ($f[0] -eq 'SIZE') { $total = [int64]$f[1] }
      elseif ($f[0] -eq 'SHA256') { $whole = $f[1] }
      elseif ($f[0] -eq 'COUNT') { $count = [int]$f[1] }
      elseif ($f[0] -eq 'P') { $parts += [pscustomobject]@{ No = [int]$f[1]; Name = $f[2]; Size = [int64]$f[3]; Sha = $f[4] } }
    }
  }
  if (-not $name -or $count -lt 1 -or $parts.Count -ne $count) { throw 'This join file is damaged (the part list is incomplete). Download it again.' }
  $dir = Split-Path -Parent $env:SELF

  Say ('Joining: ' + $name)
  Say ('Folder : ' + $dir)
  Say ('Parts  : ' + $count)
  Say ''

  # ---- 1. every part present with the right size?
  $bad = @()
  foreach ($p in $parts) {
    $pp = Join-Path $dir $p.Name
    if (-not (Test-Path -LiteralPath $pp -PathType Leaf)) { $bad += ('  MISSING    : ' + $p.Name) }
    else {
      $len = (Get-Item -LiteralPath $pp).Length
      if ($len -ne $p.Size) { $bad += ('  WRONG SIZE : ' + $p.Name + ' is ' + $len + ' bytes, should be ' + $p.Size + ' (probably an unfinished download)') }
    }
  }
  if ($bad.Count -gt 0) {
    throw (($bad -join "`n") + "`n`n" + $bad.Count + ' part(s) are missing or incomplete. Download them again into this same folder, then run this again.')
  }

  # ---- 2. enough room?
  $free = $null
  try { $free = (New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($dir))).AvailableFreeSpace } catch { }
  if ($free -ne $null -and $free -lt $total) {
    throw ('Not enough free space here. The joined file needs ' + [math]::Ceiling($total / 1MB) + ' MB free (you have ' + [math]::Floor($free / 1MB) + ' MB).')
  }

  # ---- 3. pick a name that does not exist (never overwrite)
  $ext = [IO.Path]::GetExtension($name)
  $base = [IO.Path]::GetFileNameWithoutExtension($name)
  $out = Join-Path $dir $name
  $n = 0
  while (Test-Path -LiteralPath $out) {
    $n++
    if ($n -eq 1) { $out = Join-Path $dir ($base + ' (joined)' + $ext) }
    else { $out = Join-Path $dir ($base + ' (joined ' + $n + ')' + $ext) }
  }
  if ($n -gt 0) { Say ('"' + $name + '" already exists here, so the result will be saved as "' + (Split-Path -Leaf $out) + '".'); Say '' }

  # ---- 4. join, checking each part as it goes
  $tmp = $out + '.joining'
  if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
  $buf = New-Object byte[] 4194304
  $wsha = [Security.Cryptography.SHA256]::Create()
  $fs = [IO.FileStream]::new($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None, 1048576)
  $sw = [Diagnostics.Stopwatch]::StartNew()
  foreach ($p in $parts) {
    $pp = Join-Path $dir $p.Name
    $psha = [Security.Cryptography.SHA256]::Create()
    $src = [IO.FileStream]::new($pp, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read, 1048576)
    $done = [int64]0
    while (($r = $src.Read($buf, 0, $buf.Length)) -gt 0) {
      $fs.Write($buf, 0, $r)
      [void]$psha.TransformBlock($buf, 0, $r, $null, 0)
      [void]$wsha.TransformBlock($buf, 0, $r, $null, 0)
      $done += $r
      if ($sw.ElapsedMilliseconds -gt 500) {
        $pct = [int](100 * $done / $p.Size)
        Write-Host -NoNewline ("`r  Part {0} of {1}: {2}%   " -f $p.No, $count, $pct)
        $sw.Restart()
      }
    }
    $src.Close(); $src = $null
    [void]$psha.TransformFinalBlock($buf, 0, 0)
    $h = ([BitConverter]::ToString($psha.Hash)).Replace('-', '').ToLower()
    if ($h -ne $p.Sha) {
      throw ("`nPart " + $p.No + ' (' + $p.Name + ') is damaged. Download that one part again from MEGA, then run this again. Nothing was kept.')
    }
    Write-Host ("`r  Part {0} of {1}: ok        " -f $p.No, $count)
  }
  $fs.Flush(); $fs.Close(); $fs = $null

  # ---- 5. check the whole file
  [void]$wsha.TransformFinalBlock($buf, 0, 0)
  $wh = ([BitConverter]::ToString($wsha.Hash)).Replace('-', '').ToLower()
  if ((Get-Item -LiteralPath $tmp).Length -ne $total) { throw 'The joined file has the wrong size. Nothing was kept.' }
  if ($wh -ne $whole) { throw 'The joined file does not match the original. Nothing was kept.' }
  [IO.File]::Move($tmp, $out)
  $ok = $true
  Say ''
  Say 'DONE. Your file is here:' 'Green'
  Say ('  ' + $out) 'Green'
  Say 'The part files and this helper were not touched; delete them yourself if you want the space back.'
}
catch { $problem = $_.Exception.Message }
finally {
  if ($src) { try { $src.Close() } catch { } }
  if ($fs) { try { $fs.Close() } catch { } }
  if (-not $ok -and $tmp -and (Test-Path -LiteralPath $tmp)) { try { Remove-Item -LiteralPath $tmp -Force } catch { } }
}
if ($problem) {
  Say ''
  Say ('PROBLEM: ' + $problem) 'Red'
  Say ''
  exit 1
}
exit 0
#__DATA__
'''


def render_sh(m):
    text = _SH_TEMPLATE.replace("@@NAME@@", m["name"]) + manifest_data_text(m)
    return text.replace("\r\n", "\n")


def render_cmd(m):
    name = m["name"]
    shown = _ascii(name).replace("%", "%%")
    prefix = _ascii(name).replace("%", "%%")
    if _ascii(name) != name:   # non-ASCII name: cannot be typed reliably in a batch file
        fallback = 'copy /b "*.part*" "joined-file"   (then rename joined-file to the original name)'
    else:
        fallback = 'copy /b "%s.part*" "%s"' % (prefix, shown)
    text = (_CMD_TEMPLATE.replace("@@TITLE@@", _ascii(name, "_").replace("%", "_"))
            .replace("@@FALLBACK@@", fallback)) + manifest_data_text(m)
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def write_join_files(m, out_dir):
    """Write the three join files for one split file into out_dir; returns {kind: path}."""
    os.makedirs(out_dir, exist_ok=True)
    names = join_file_names(m["name"])
    bodies = {"cmd": render_cmd(m), "command": render_sh(m), "sh": render_sh(m)}
    paths = {}
    for kind, body in bodies.items():
        p = os.path.join(out_dir, names[kind])
        with open(p, "wb") as f:           # bytes: keeps CRLF for .cmd and LF for the shell files
            f.write(body.encode("utf-8"))
        if kind != "cmd":
            try:
                os.chmod(p, 0o755)
            except OSError:
                pass
        paths[kind] = p
    return paths
