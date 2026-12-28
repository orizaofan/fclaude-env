"""Relay a local terminal to a private PTY, including resize and hangup."""
import fcntl
import os
import select
import signal
import termios
import tty


def window_size():
    return fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8))


def _write(fd, data):
    while data:
        data = data[os.write(fd, data):]


def relay(master, proc, input_filter=None):
    saved = termios.tcgetattr(0)

    def resize(*_):
        fcntl.ioctl(master, termios.TIOCSWINSZ, window_size())
        proc.send_signal(signal.SIGWINCH)

    def hangup(*_):
        raise SystemExit(0)

    old = signal.signal(signal.SIGWINCH, resize)
    hup = signal.signal(signal.SIGHUP, hangup)
    try:
        tty.setraw(0)
        resize()
        while proc.poll() is None:
            ready = select.select([0, master], [], [], .25)[0]
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                _write(1, data)
            if 0 in ready:
                data = os.read(0, 16384)
                if not data:
                    break
                if input_filter:
                    input_filter(data)
                _write(master, data)
    finally:
        signal.signal(signal.SIGWINCH, old)
        signal.signal(signal.SIGHUP, hup)
        termios.tcsetattr(0, termios.TCSADRAIN, saved)
