#!/usr/bin/env python3
"""Separate a track into stems, cached where beatmapper keeps them.

Usage: stems.py AUDIO_FILE [--check] [--model NAME] [--device auto|cpu|mps|cuda]
                           [--no-compress]
       stems.py --probe      exit 0 if the separator is installed, else 2

The standalone front end to the stem cache, for anything that is not
beatmapper itself: the karaoke server runs it, and so can a shell.  It runs
under any python3 -- the Demucs separation runs in a child process under
external/venv-stems/bin/python (scripts/setup-stems.sh), so the caller needs
neither torch nor the venv on its own path.

One track, one answer, in the same shape stems_demucs.py gives:
    progress<TAB>0.42            while separating (fraction done)
    status<TAB>text              phase changes (waiting, loading, compressing)
    stem<TAB>name<TAB>/path      one per stem, once they are all there
Exit codes: 0 done, 1 failed, 2 the separator is not installed,
            3 (--check only) not cached.

The cache is beatmapper's own: ~/.cache/beatmapper/stems/<hash>/ keyed on the
track's realpath, size, mtime and the model (stems_demucs.cache_dir), so a
track separated here is already separated in beatmapper and the other way
round.  Unlike beatmapper, which shows the wav stems at once and compresses
them later in the background, this compresses before it answers
(stems_compress.py, CBR mp3 at the source's bit rate): its callers fetch the
stems over a network, where the wav would be six times the bytes.
--no-compress leaves them as wav.

Two separations of the same track -- beatmapper and the server, or two
servers -- would each spend the GPU on it and race to write the same files, so
a lock file beside the cache directory makes the second one wait and then
answer from the cache.  stderr of the separator goes to
~/.cache/beatmapper/stems/log.txt, as it does from beatmapper.
"""
import argparse
import fcntl
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from stems_demucs import CACHE_ROOT, cache_dir, cached_stems, emit  # noqa: E402
import stems_compress  # noqa: E402


def separator_python():
    """The venv's interpreter, or None if setup-stems.sh has not been run."""
    py = os.path.join(os.path.dirname(HERE), "external", "venv-stems", "bin", "python")
    return py if os.access(py, os.X_OK) else None


def answer(stems):
    for n, p in stems:
        emit("stem", n, p)
    return 0


def compress(d, audio, log):
    ffmpeg = stems_compress.find_tool("ffmpeg")
    ffprobe = stems_compress.find_tool("ffprobe")
    if not ffmpeg or not ffprobe:
        log.write("[stems] ffmpeg/ffprobe not found; leaving the stems as wav\n")
        return
    emit("status", "compressing")
    res = stems_compress.compress_dir(d, audio, ffmpeg, ffprobe, log=log)
    if res == "busy":
        # beatmapper's own background compressor has the directory: the wav
        # files are still complete and readable, so answer with what is there.
        log.write(f"[stems] {d}: compression already under way elsewhere\n")


def separate(audio, args, d, log):
    py = separator_python()
    if not py:
        emit("status", "failed: the separator is not installed (make stems-model in beatmapper)")
        return 2
    cmd = [py, os.path.join(HERE, "stems_demucs.py"), audio,
           "--model", args.model, "--device", args.device]
    child = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log, text=True, bufsize=1)
    try:
        for line in child.stdout:
            # The stem lines are this script's to give, once compressed.
            if line.startswith(("progress\t", "status\t")):
                sys.stdout.write(line)
                sys.stdout.flush()
        rc = child.wait()
    except BaseException:
        child.kill()
        raise
    if rc != 0 or cached_stems(d) is None:
        emit("status", f"failed: the separator exited with {rc} (see {CACHE_ROOT}/log.txt)")
        return 1
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("audio", nargs="?")
    ap.add_argument("--probe", action="store_true",
                    help="only say whether the separator is installed (exit 0 or 2)")
    ap.add_argument("--model", default="htdemucs_6s")
    ap.add_argument("--device", default="auto")
    ap.add_argument("--check", action="store_true", help="only answer from the cache")
    ap.add_argument("--no-compress", action="store_true", help="leave the stems as wav")
    args = ap.parse_args()

    if args.probe:
        return 0 if separator_python() else 2
    if not args.audio:
        ap.error("an audio file is required")
    if not os.path.isfile(args.audio):
        sys.stderr.write(f"no such file: {args.audio}\n")
        return 1
    audio = os.path.realpath(args.audio)
    d = cache_dir(audio, args.model)

    stems = cached_stems(d)
    if args.check:
        return answer(stems) if stems is not None else 3

    os.makedirs(CACHE_ROOT, exist_ok=True)
    log = open(os.path.join(CACHE_ROOT, "log.txt"), "a")
    lock = open(d + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        emit("status", "waiting for another separation of this track")
        fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        if cached_stems(d) is None:
            rc = separate(audio, args, d, log)
            if rc:
                return rc
        if not args.no_compress:
            compress(d, audio, log)
        stems = cached_stems(d)
        if stems is None:
            emit("status", "failed: the cache directory went away")
            return 1
        return answer(stems)
    finally:
        log.flush()
        fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__":
    sys.exit(main())
