#!/usr/bin/python3 -I
"""Maintain access to local Bot API downloads, never to its session files."""

import logging
import os
import socket
import stat
import subprocess
import sys

import pyinotify

ROOT = '/var/lib/telegram-bot-api'
USER = sys.argv[1]
WATCH = pyinotify.IN_CREATE | pyinotify.IN_MOVED_TO | pyinotify.IN_ONLYDIR | pyinotify.IN_DONT_FOLLOW


def grant(fd, permissions):
    # Token-bearing paths must not appear in argv or the journal.
    subprocess.run(['/usr/bin/setfacl', '-m', permissions, f'/proc/self/fd/{fd}'],
                   pass_fds=(fd,), check=True, stderr=subprocess.DEVNULL)


def fail(error):
    if not isinstance(error, FileNotFoundError) or error.filename == ROOT:
        raise error


def reconcile():
    for path, dirs, files, fd in os.fwalk(ROOT, onerror=fail):
        depth = path.count('/') - ROOT.count('/')
        if depth < 2:
            if watches.add_watch(path, WATCH)[path] < 0:
                raise RuntimeError('Cannot watch Telegram directory')
            grant(fd, f'u:{USER}:r-x,d:u:{USER}:r-x')
            # Enumerate again under the watch so a simultaneous mkdir cannot be lost.
            with os.scandir(fd) as entries:
                dirs[:] = [e.name for e in entries if e.is_dir(follow_symlinks=False)]
            continue

        dirs.clear()
        # mkdir(0750) clamps the inherited mask. Only media directories need unlink.
        grant(fd, f'u:{USER}:rwx,d:u:{USER}:r-x')
        for name in files:
            try:
                media = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                continue
            try:
                info = os.fstat(media)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_mode & stat.S_IRGRP:
                    grant(media, f'u:{USER}:r--')
            finally:
                os.close(media)


def created(event):
    if event.dir or event.mask & pyinotify.IN_Q_OVERFLOW:
        reconcile()


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        watches = pyinotify.WatchManager()
        notifier = pyinotify.Notifier(watches, default_proc_fun=created)
        reconcile()
        if sys.argv[2:] == ['--once']:
            sys.exit(0)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            notify.sendto(b'READY=1', os.environ['NOTIFY_SOCKET'].replace('@', '\0', 1))
        notifier.loop()
    except Exception as error:
        sys.exit(f'Telegram ACL reconciliation failed: {type(error).__name__}')
