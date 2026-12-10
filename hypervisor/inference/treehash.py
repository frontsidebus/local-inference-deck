#!/usr/bin/python3 -I
"""sha256 of a directory tree: the content identity of a native llama.cpp build.

    treehash.py DIR        print the tree's sha256

A build is installed in the container at /opt/llama.cpp/<build>-<first 16 hex of this hash>, so the path in a
llama-swap cmd names the bytes it runs, as an image digest does for a Docker image. inference-setup.sh checks
the hash against its pin before it installs a build; inference-serving checks it again on every read.

The hash covers every file's path and content, not modes, owners or times:

    sha256 of the lines "<entry>  <relative path>\\n", sorted by path, where <entry> is
      the sha256 of the content      a regular file
      the sha256 of the content      a symlink to a file in the same directory (libfoo.so -> libfoo.so.1): the
                                     hash is the same whether a copy kept the link or wrote the file out
      link:<target>                  any other symlink; it is never followed
      other                          anything else (a device, a socket)

Every open is relative to the directory's own descriptor and refuses symlinks, so a tree that someone else can
write to (a container's root filesystem, read by root on the host) cannot point the reader outside itself.
Stdlib only.
"""
import hashlib
import os
import stat
import sys

HEX = 16            # hex digits of the hash in an install directory's name
_CHUNK = 1 << 20
_MAX_LINKS = 8


def _file_sha256(name: str, dir_fd: int) -> str:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "other"
        h = hashlib.sha256()
        while True:
            b = os.read(fd, _CHUNK)
            if not b:
                return h.hexdigest()
            h.update(b)
    finally:
        os.close(fd)


def _entry(name: str, dir_fd: int) -> str:
    """The <entry> of one directory member that is not itself a directory."""
    target = name
    for _ in range(_MAX_LINKS):
        mode = os.lstat(target, dir_fd=dir_fd).st_mode
        if stat.S_ISREG(mode):
            return _file_sha256(target, dir_fd)
        if not stat.S_ISLNK(mode):
            return "other"
        nxt = os.readlink(target, dir_fd=dir_fd)
        if "/" in nxt or nxt in ("", ".", ".."):
            break
        target = nxt
    return "link:" + os.readlink(name, dir_fd=dir_fd)


def _walk(dir_fd: int, prefix: str, out: list) -> None:
    for name in sorted(os.listdir(dir_fd)):
        rel = prefix + name
        if stat.S_ISDIR(os.lstat(name, dir_fd=dir_fd).st_mode):
            sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                _walk(sub, rel + "/", out)
            finally:
                os.close(sub)
            continue
        try:
            out.append((rel, _entry(name, dir_fd)))
        except FileNotFoundError:               # a dangling same-directory link
            out.append((rel, "link:" + os.readlink(name, dir_fd=dir_fd)))


def tree_sha256(dir_fd: int) -> str:
    """The tree hash of the directory open at dir_fd."""
    out = []
    _walk(dir_fd, "", out)
    h = hashlib.sha256()
    for rel, entry in sorted(out):
        h.update(f"{entry}  {rel}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def tree_sha256_path(path: str) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return tree_sha256(fd)
    finally:
        os.close(fd)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        sys.exit(__doc__.split("\n\n")[1].strip())
    try:
        print(tree_sha256_path(sys.argv[1]))
    except OSError as e:
        sys.exit(f"treehash: {e.filename or sys.argv[1]}: {e.strerror}")
