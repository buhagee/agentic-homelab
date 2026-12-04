import os
from pathlib import Path
import select
import subprocess
import tempfile
import unittest


LAUNCHER = Path(__file__).resolve().parents[3] / "infrastructure/dev-agent/live-browser"


class BrowserLifecycle(unittest.TestCase):
    def test_concurrent_sessions_stop_independently(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            server = root / "Xtigervnc"
            server.write_text("""#!/usr/bin/env python3
import os, signal, sys
args = sys.argv
assert args[args.index('-rfbport') + 1] == '-1'
assert args[args.index('-nolisten') + 1] == 'tcp'
os.write(int(args[args.index('-displayfd') + 1]), b'91\\n')
signal.pause()
""")
            server.chmod(0o700)
            node = root / "node"
            node.write_text("#!/bin/sh\nexec sleep 30\n")
            node.chmod(0o700)
            env = dict(os.environ, HOME=name, PATH=name + ':' + os.environ['PATH'])
            sessions = []
            for _ in range(2):
                child = subprocess.Popen([LAUNCHER, 'start', root], env=env,
                                         stdout=subprocess.PIPE, text=True)
                self.addCleanup(child.stdout.close)
                self.addCleanup(child.wait, 5)
                self.addCleanup(child.terminate)
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                line = child.stdout.readline()
                self.assertTrue(line.startswith('Session '), line)
                directory = Path(line.strip().split(' ', 1)[1])
                self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
                sessions.append((child, directory))
            for child, directory in sessions:
                for command, result in [('status', 'running'), ('stop', 'stopping')]:
                    output = subprocess.check_output([LAUNCHER, command, directory], text=True)
                    self.assertEqual(output.strip(), result)
                self.assertEqual(child.wait(5), 0)
                self.assertFalse(directory.exists())
