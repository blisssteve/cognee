#!/usr/bin/env python3
"""
scripts/cognee_bounded_io.py

Robust, bounded positional I/O helper (os.pwrite / os.pread) with 64KiB buffers,
incremental SHA256 calculation, and finite monotonic retry loops on transient ENOMEM.
Designed for 9p / WSL /mnt/ mounts where large writes or memory pressure cause transient ENOMEM.

Contract:
- CLI global options come BEFORE subcommand:
  e.g. `cognee_bounded_io.py [--retry-deadline S] [--max-retries N] ... write --output FILE`
- Subcommands:
  - write: {"status": "ok", "bytes_written": N, "sha256": "...", "path": "..."} to stdout
  - hash:  {"status": "ok", "bytes_hashed": N, "sha256": "...", "path": "..."} to stdout
  - read:  streams raw binary bytes to stdout (no JSON on stdout; logs error JSON to stderr on failure)
- On any failure: returns non-zero exit code, emits JSON error / diagnostic to stderr.
- Exclusive creation on write (O_CREAT | O_EXCL, with O_NOFOLLOW where available) prevents silent truncation.
- Fails closed if fchmod cannot enforce requested mode.
- Preserves partial files on failure (does not unlink, preserving forensic evidence).
- Bounded monotonic per-stall retry deadline (default 30s) and max-attempt cap.
- Periodic optional cache hint with bounded 64KiB I/O and sync before cache eviction, avoiding disk-wide global ops.
- Python module exports:
  write_from_stdin(output_path, ...)
  hash_file(target_path, ...)
  read_to_stdout(target_path, ...)
"""

import argparse
import errno
import hashlib
import json
import os
import sys
import time

CHUNK_SIZE = 64 * 1024  # 64 KiB
DEFAULT_MAX_RETRIES = 5
DEFAULT_INITIAL_BACKOFF = 0.05
DEFAULT_BACKOFF_FACTOR = 2.0
DEFAULT_MAX_BACKOFF = 1.0
DEFAULT_RETRY_DEADLINE = 30.0  # 30 seconds monotonic deadline per stall point


def _write_chunk_bounded(fd, data, offset, max_retries, initial_backoff, backoff_factor, max_backoff, retry_deadline):
    """
    Writes `data` to `fd` starting at `offset` using os.pwrite.
    Handles partial writes and retries on transient ENOMEM / EAGAIN / EWOULDBLOCK.
    Monotonic deadline resets on forward progress (stall deadline).
    Raises OSError on exhaustion, deadline expiry, zero progress, or non-retryable error.
    Returns total bytes written for this chunk.
    """
    total_written = 0
    remaining = len(data)

    while remaining > 0:
        chunk_offset = offset + total_written
        slice_to_write = data[total_written:]
        retries = 0
        backoff = initial_backoff
        stall_deadline = time.monotonic() + retry_deadline

        while True:
            try:
                n = os.pwrite(fd, slice_to_write, chunk_offset)
                if n <= 0:
                    raise OSError(errno.EIO, f"Zero bytes written via pwrite at offset {chunk_offset}")
                total_written += n
                remaining -= n
                break
            except OSError as exc:
                if exc.errno in (errno.ENOMEM, errno.EAGAIN, errno.EWOULDBLOCK):
                    retries += 1
                    now = time.monotonic()
                    if retries > max_retries:
                        raise OSError(
                            exc.errno,
                            f"Exhausted retries ({max_retries}) on transient write error at offset {chunk_offset}: {exc}"
                        )
                    if now >= stall_deadline:
                        raise OSError(
                            exc.errno,
                            f"Exceeded stall retry deadline ({retry_deadline}s) on transient write error at offset {chunk_offset}: {exc}"
                        )
                    sleep_time = min(backoff, max(0.0, stall_deadline - now))
                    time.sleep(sleep_time)
                    backoff = min(backoff * backoff_factor, max_backoff)
                else:
                    raise

    return total_written


def _read_chunk_bounded(fd, count, offset, max_retries, initial_backoff, backoff_factor, max_backoff, retry_deadline):
    """
    Reads up to `count` bytes from `fd` starting at `offset` using os.pread.
    Handles short preads by looping until count is reached or EOF is hit.
    Handles transient ENOMEM / EAGAIN / EWOULDBLOCK with finite monotonic backoff.
    Returns bytes read (can be less than count on EOF, empty at EOF).
    """
    chunks = []
    bytes_read_so_far = 0

    while bytes_read_so_far < count:
        cur_offset = offset + bytes_read_so_far
        needed = count - bytes_read_so_far
        retries = 0
        backoff = initial_backoff
        stall_deadline = time.monotonic() + retry_deadline

        while True:
            try:
                piece = os.pread(fd, needed, cur_offset)
                if not piece:
                    # Reached EOF
                    return b"".join(chunks)
                chunks.append(piece)
                bytes_read_so_far += len(piece)
                break
            except OSError as exc:
                if exc.errno in (errno.ENOMEM, errno.EAGAIN, errno.EWOULDBLOCK):
                    retries += 1
                    now = time.monotonic()
                    if retries > max_retries:
                        raise OSError(
                            exc.errno,
                            f"Exhausted retries ({max_retries}) on transient read error at offset {cur_offset}: {exc}"
                        )
                    if now >= stall_deadline:
                        raise OSError(
                            exc.errno,
                            f"Exceeded stall retry deadline ({retry_deadline}s) on transient read error at offset {cur_offset}: {exc}"
                        )
                    sleep_time = min(backoff, max(0.0, stall_deadline - now))
                    time.sleep(sleep_time)
                    backoff = min(backoff * backoff_factor, max_backoff)
                else:
                    raise

    return b"".join(chunks)


def _write_stdout_robust(buffer_obj, data):
    """
    Robustly writes binary data to a stdout buffer (handling short writes,
    zero-length writes, None returns, and retries on transient errors).
    """
    total_written = 0
    remaining = len(data)
    zero_writes = 0

    while remaining > 0:
        slice_to_write = data[total_written:]
        try:
            n = buffer_obj.write(slice_to_write)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                time.sleep(0.01)
                continue
            raise

        if n is None:
            # Some stream implementations return None on non-blocking; try again
            time.sleep(0.01)
            continue
        if n == 0:
            zero_writes += 1
            if zero_writes > 10:
                raise OSError(errno.EIO, f"Zero bytes written to stdout after {zero_writes} attempts at offset {total_written}")
            time.sleep(0.01)
            continue

        zero_writes = 0
        total_written += n
        remaining -= n

    return total_written


def _advise_cache_dontneed(fd, offset, length):
    """
    Scoped cache hint with sync before eviction to avoid dropping dirty pages.
    Never runs global or disk-wide cache operations.
    """
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED") and length > 0:
        try:
            # Sync range or fsync before cache hint so dirty data is persisted
            sync_file_range = getattr(os, "sync_file_range", None)
            if sync_file_range is not None:
                flags = (
                    getattr(os, "SYNC_FILE_RANGE_WAIT_BEFORE", 0)
                    | getattr(os, "SYNC_FILE_RANGE_WRITE", 0)
                    | getattr(os, "SYNC_FILE_RANGE_WAIT_AFTER", 0)
                )
                try:
                    sync_file_range(fd, offset, length, flags)
                except OSError:
                    os.fsync(fd)
            else:
                os.fsync(fd)
            os.posix_fadvise(fd, offset, length, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def write_from_stdin(output_path, max_retries=DEFAULT_MAX_RETRIES,
                     initial_backoff=DEFAULT_INITIAL_BACKOFF,
                     backoff_factor=DEFAULT_BACKOFF_FACTOR,
                     max_backoff=DEFAULT_MAX_BACKOFF,
                     retry_deadline=DEFAULT_RETRY_DEADLINE,
                     file_mode=0o600):
    """
    Consumes binary stdin in 64KiB chunks, writes incrementally using os.pwrite,
    updates SHA256 hash incrementally, calls os.fsync on completion, and returns metadata.
    Uses exclusive creation (O_CREAT | O_EXCL) and fails closed if fchmod fails.
    Preserves partial file evidence on failure without unlinking.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    o_binary = getattr(os, "O_BINARY", 0)
    flags |= o_binary
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags |= o_nofollow

    hasher = hashlib.sha256()
    total_bytes = 0

    fd = os.open(output_path, flags, file_mode)
    try:
        # Fail closed if fchmod cannot enforce requested mode
        try:
            os.fchmod(fd, file_mode)
        except OSError as exc:
            raise OSError(
                exc.errno or errno.EPERM,
                f"Failed to enforce requested mode {oct(file_mode)} on {output_path}: {exc}"
            )

        stdin_bin = sys.stdin.buffer
        while True:
            chunk = stdin_bin.read(CHUNK_SIZE)
            if not chunk:
                break
            # Incremental SHA256 hashed once per received input buffer
            hasher.update(chunk)
            written = _write_chunk_bounded(
                fd=fd,
                data=chunk,
                offset=total_bytes,
                max_retries=max_retries,
                initial_backoff=initial_backoff,
                backoff_factor=backoff_factor,
                max_backoff=max_backoff,
                retry_deadline=retry_deadline
            )
            # Periodic scoped cache hint for bounded 64KiB chunk
            _advise_cache_dontneed(fd, total_bytes, written)
            total_bytes += written

        # Final fsync buffers to storage
        os.fsync(fd)
        if total_bytes > 0:
            _advise_cache_dontneed(fd, 0, total_bytes)
    except Exception:
        # Preserve partial file evidence on failure; do NOT unlink
        raise
    finally:
        os.close(fd)

    digest = hasher.hexdigest()
    return {
        "status": "ok",
        "bytes_written": total_bytes,
        "sha256": digest,
        "path": os.path.abspath(output_path)
    }


def hash_file(target_path, max_retries=DEFAULT_MAX_RETRIES,
              initial_backoff=DEFAULT_INITIAL_BACKOFF,
              backoff_factor=DEFAULT_BACKOFF_FACTOR,
              max_backoff=DEFAULT_MAX_BACKOFF,
              retry_deadline=DEFAULT_RETRY_DEADLINE):
    """
    Reads `target_path` in 64KiB chunks using bounded os.pread, computing incremental SHA256.
    Returns metadata dict.
    """
    flags = os.O_RDONLY
    o_binary = getattr(os, "O_BINARY", 0)
    flags |= o_binary
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags |= o_nofollow

    fd = os.open(target_path, flags)
    hasher = hashlib.sha256()
    total_bytes = 0

    try:
        offset = 0
        while True:
            chunk = _read_chunk_bounded(
                fd=fd,
                count=CHUNK_SIZE,
                offset=offset,
                max_retries=max_retries,
                initial_backoff=initial_backoff,
                backoff_factor=backoff_factor,
                max_backoff=max_backoff,
                retry_deadline=retry_deadline
            )
            if not chunk:
                break
            hasher.update(chunk)
            _advise_cache_dontneed(fd, offset, len(chunk))
            offset += len(chunk)
            total_bytes += len(chunk)

        if total_bytes > 0:
            _advise_cache_dontneed(fd, 0, total_bytes)
    finally:
        os.close(fd)

    return {
        "status": "ok",
        "bytes_hashed": total_bytes,
        "sha256": hasher.hexdigest(),
        "path": os.path.abspath(target_path)
    }


def read_to_stdout(target_path, max_retries=DEFAULT_MAX_RETRIES,
                   initial_backoff=DEFAULT_INITIAL_BACKOFF,
                   backoff_factor=DEFAULT_BACKOFF_FACTOR,
                   max_backoff=DEFAULT_MAX_BACKOFF,
                   retry_deadline=DEFAULT_RETRY_DEADLINE):
    """
    Reads `target_path` in 64KiB chunks using os.pread and emits bytes robustly to sys.stdout.buffer.
    """
    flags = os.O_RDONLY
    o_binary = getattr(os, "O_BINARY", 0)
    flags |= o_binary
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags |= o_nofollow

    fd = os.open(target_path, flags)
    stdout_bin = sys.stdout.buffer
    total_bytes = 0

    try:
        offset = 0
        while True:
            chunk = _read_chunk_bounded(
                fd=fd,
                count=CHUNK_SIZE,
                offset=offset,
                max_retries=max_retries,
                initial_backoff=initial_backoff,
                backoff_factor=backoff_factor,
                max_backoff=max_backoff,
                retry_deadline=retry_deadline
            )
            if not chunk:
                break
            _write_stdout_robust(stdout_bin, chunk)
            _advise_cache_dontneed(fd, offset, len(chunk))
            offset += len(chunk)
            total_bytes += len(chunk)
        stdout_bin.flush()
        if total_bytes > 0:
            _advise_cache_dontneed(fd, 0, total_bytes)
    finally:
        os.close(fd)

    return total_bytes


def _parse_positive_int(val_str):
    try:
        val = int(val_str)
        if val <= 0:
            raise ValueError()
        return val
    except Exception:
        raise argparse.ArgumentTypeError(f"Must be a positive integer, got '{val_str}'")


def _parse_non_negative_int(val_str):
    try:
        val = int(val_str)
        if val < 0:
            raise ValueError()
        return val
    except Exception:
        raise argparse.ArgumentTypeError(f"Must be a non-negative integer, got '{val_str}'")


def _parse_positive_float(val_str):
    try:
        val = float(val_str)
        if val <= 0 or not (val == val):  # check nan
            raise ValueError()
        return val
    except Exception:
        raise argparse.ArgumentTypeError(f"Must be a positive finite float, got '{val_str}'")


def _parse_mode(mode_str):
    try:
        val = int(mode_str, 8)
        if val < 0 or val > 0o7777:
            raise ValueError()
        return val
    except Exception:
        raise argparse.ArgumentTypeError(f"Invalid octal file mode: '{mode_str}'")


def main():
    parser = argparse.ArgumentParser(
        description="Bounded 64KiB positional I/O helper with retry.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    # Global options BEFORE subcommand
    parser.add_argument("--max-retries", type=_parse_non_negative_int, default=DEFAULT_MAX_RETRIES,
                        help="Max retry attempts on ENOMEM")
    parser.add_argument("--retry-deadline", type=_parse_positive_float, default=DEFAULT_RETRY_DEADLINE,
                        help="Per-stall monotonic retry deadline in seconds")
    parser.add_argument("--initial-backoff", type=_parse_positive_float, default=DEFAULT_INITIAL_BACKOFF,
                        help="Initial retry sleep in seconds")
    parser.add_argument("--backoff-factor", type=_parse_positive_float, default=DEFAULT_BACKOFF_FACTOR,
                        help="Multiplier per retry")
    parser.add_argument("--max-backoff", type=_parse_positive_float, default=DEFAULT_MAX_BACKOFF,
                        help="Max sleep between retries")

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # write
    p_write = subparsers.add_parser("write", help="Stream stdin to file with bounded pwrite")
    p_write.add_argument("--output", "-o", required=True, help="Destination output file path")
    p_write.add_argument("--mode", type=_parse_mode, default=0o600, help="File permission mode (default 0600)")

    # hash
    p_hash = subparsers.add_parser("hash", help="Hash file with bounded pread")
    p_hash.add_argument("--path", "-p", required=True, help="Path to file to hash")

    # read
    p_read = subparsers.add_parser("read", help="Stream file to stdout with bounded pread")
    p_read.add_argument("--path", "-p", required=True, help="Path to file to read")

    args = parser.parse_args()

    try:
        if args.subcommand == "write":
            res = write_from_stdin(
                output_path=args.output,
                max_retries=args.max_retries,
                initial_backoff=args.initial_backoff,
                backoff_factor=args.backoff_factor,
                max_backoff=args.max_backoff,
                retry_deadline=args.retry_deadline,
                file_mode=args.mode
            )
            sys.stdout.write(json.dumps(res) + "\n")
            sys.stdout.flush()
        elif args.subcommand == "hash":
            res = hash_file(
                target_path=args.path,
                max_retries=args.max_retries,
                initial_backoff=args.initial_backoff,
                backoff_factor=args.backoff_factor,
                max_backoff=args.max_backoff,
                retry_deadline=args.retry_deadline
            )
            sys.stdout.write(json.dumps(res) + "\n")
            sys.stdout.flush()
        elif args.subcommand == "read":
            read_to_stdout(
                target_path=args.path,
                max_retries=args.max_retries,
                initial_backoff=args.initial_backoff,
                backoff_factor=args.backoff_factor,
                max_backoff=args.max_backoff,
                retry_deadline=args.retry_deadline
            )
    except Exception as exc:
        err_payload: dict[str, object] = {
            "status": "error",
            "error_type": type(exc).__name__,
            "message": str(exc)
        }
        if isinstance(exc, OSError) and exc.errno is not None:
            err_payload["errno"] = exc.errno
            err_payload["strerror"] = str(exc.strerror)
        sys.stderr.write(json.dumps(err_payload) + "\n")
        sys.stderr.flush()
        sys.exit(1)


if __name__ == "__main__":
    main()
