"""Block F: scripts/backup.py — online SQLite backup, verification and offline restore."""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
import backup  # noqa: E402
from forge_link import Store, digest, read_private_json  # noqa: E402

POSIX = os.name != 'nt'
SECRET = 'plaintext-token-' + 'x9' * 20


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = backup.main(list(map(str, argv)))
    return code, out.getvalue(), err.getvalue()


def rows(path, table='nodes'):
    c = sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True)
    try:
        return [r[0] for r in c.execute('SELECT id FROM %s ORDER BY rowid' % table)]
    finally:
        c.close()


def add_node(c, i):
    c.execute("INSERT INTO nodes(id,name,kind,token_hash,grants) VALUES(?,?,?,?,?)",
              ('n%06d' % i, 'node ' + SECRET, 'vps', digest(SECRET), '[]'))


@unittest.skipUnless(POSIX, 'POSIX permissions and O_NOFOLLOW')
class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        self.dest = self.root / 'backups'
        self.db = self.data / 'forge.sqlite3'
        Store(self.db)
        (self.data / 'controller.json').write_text(json.dumps({
            'url': 'http://127.0.0.1:18787', 'admin_hash': digest(SECRET), 'reporter_hash': digest(SECRET + 'r')}))
        os.chmod(self.data / 'controller.json', 0o600)

    def tearDown(self):
        self.temp.cleanup()

    def backups(self):
        return sorted(p for p in self.dest.iterdir() if backup.NAME.fullmatch(p.name))

    def test_captures_uncheckpointed_wal_rows_while_writer_is_active(self):
        writer = sqlite3.connect(self.db, isolation_level=None)
        writer.execute('PRAGMA wal_autocheckpoint=0')  # Committed rows stay only in the WAL.
        for i in range(200):
            add_node(writer, i)
        self.assertGreater(os.path.getsize(str(self.db) + '-wal'), 0)
        # A plain file copy of the main database would lose all of them.
        naive = self.root / 'naive.sqlite3'
        shutil.copyfile(self.db, naive)
        self.assertEqual(rows(naive), [])

        stop, written, errors = threading.Event(), [200], []
        def keep_writing():
            c = sqlite3.connect(self.db, isolation_level=None, timeout=20)
            c.execute('PRAGMA wal_autocheckpoint=0')
            try:
                while not stop.is_set():
                    add_node(c, written[0])
                    written[0] += 1
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                c.close()
        thread = threading.Thread(target=keep_writing)
        thread.start()
        try:
            time.sleep(0.05)
            code, out, err = run('backup', '--data', self.data, '--dest', self.dest)
        finally:
            stop.set()
            thread.join()
            writer.close()
        self.assertEqual((code, err, errors), (0, '', []))
        [copy] = self.backups()
        got = rows(copy)
        # A consistent snapshot: every pre-existing row plus a gap-free prefix of the concurrent ones.
        self.assertGreaterEqual(len(got), 200)
        self.assertEqual(got, ['n%06d' % i for i in range(len(got))])
        self.assertLessEqual(len(got), written[0])
        self.assertEqual(stat.S_IMODE(os.stat(copy).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dest).st_mode), 0o700)
        for suffix in ('-wal', '-shm', '-journal'):
            self.assertFalse(os.path.exists(str(copy) + suffix))
        self.assertEqual([p.name for p in self.dest.iterdir() if p.name.startswith('.tmp-')], [])
        # The live database is untouched and still has every row.
        self.assertEqual(len(rows(self.db)), written[0])

    def test_restore_to_new_directory_is_usable_by_the_controller(self):
        with Store(self.db).db() as c:
            for i in range(5):
                add_node(c, i)
            c.execute("UPDATE nodes SET revoked_at=? WHERE id='n000003'", (time.time(),))
        self.assertEqual(run('backup', '--data', self.data, '--dest', self.dest)[0], 0)
        [copy] = self.backups()
        code, out, err = run('verify', copy)
        self.assertEqual(code, 0, err)
        self.assertIn('nodes.revoked_at=sí', out)

        target = self.root / 'restored'
        code, out, err = run('restore', '--backup', copy, '--to', target)
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o700)
        for name in ('forge.sqlite3', 'controller.json'):
            self.assertEqual(stat.S_IMODE(os.stat(target / name).st_mode), 0o600)
        self.assertEqual(read_private_json(target / 'controller.json')['admin_hash'], digest(SECRET))
        restored = Store(target / 'forge.sqlite3')  # Same checks and migrations as `server`.
        with restored.db() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM nodes').fetchone()[0], 5)
            self.assertEqual(c.execute("SELECT id FROM nodes WHERE revoked_at IS NOT NULL").fetchall()[0][0],
                             'n000003')
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

        # Never restores over an existing directory, live or not.
        code, _, err = run('restore', '--backup', copy, '--to', self.data)
        self.assertEqual(code, 1)
        self.assertIn('directorio nuevo', err)
        self.assertEqual(len(rows(self.db)), 5)

    def test_logs_never_contain_tokens_hashes_or_row_contents(self):
        with Store(self.db).db() as c:
            add_node(c, 1)
        outputs = []
        outputs.append(run('backup', '--data', self.data, '--dest', self.dest))
        [copy] = self.backups()
        outputs.append(run('verify', copy))
        outputs.append(run('restore', '--backup', copy, '--to', self.root / 'r'))
        (self.data / 'controller.json').write_text('{"admin_hash": "' + SECRET + '"')  # Invalid JSON.
        time.sleep(1.1)
        outputs.append(run('backup', '--data', self.data, '--dest', self.dest))
        self.assertEqual(outputs[-1][0], 1)
        corrupt = self.root / 'corrupt.sqlite3'
        corrupt.write_text(SECRET * 50)
        os.chmod(corrupt, 0o600)
        outputs.append(run('verify', corrupt))
        self.assertEqual(outputs[-1][0], 1)
        text = '\n'.join(o + e for _, o, e in outputs)
        for secret in (SECRET, digest(SECRET), digest(SECRET + 'r'), 'x9x9'):
            self.assertNotIn(secret, text)

    def test_missing_source_is_never_created(self):
        self.db.unlink()
        for suffix in ('-wal', '-shm'):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(str(self.db) + suffix)
        code, _, err = run('backup', '--data', self.data, '--dest', self.dest)
        self.assertEqual(code, 1)
        self.assertFalse(os.path.lexists(self.db))
        self.assertEqual(self.backups(), [])
        with self.assertRaises(FileNotFoundError):
            backup.connect_readonly(self.db)
        # mode=ro is the second barrier: SQLite itself refuses to create the file.
        with self.assertRaises(sqlite3.OperationalError):
            sqlite3.connect('file:' + str(self.db) + '?mode=ro', uri=True).execute('SELECT 1 FROM sqlite_master')
        self.assertFalse(os.path.lexists(self.db))

    def test_refuses_symlinks_and_destinations_overlapping_live_data(self):
        cases = []
        # Destination is the data directory or inside it.
        cases.append(('--dest', self.data))
        cases.append(('--dest', self.data / 'backups'))
        # Destination is a symlink to a directory.
        real = self.root / 'real'
        real.mkdir(mode=0o700)
        (self.root / 'link').symlink_to(real)
        cases.append(('--dest', self.root / 'link'))
        for flag, value in cases:
            code, _, err = run('backup', '--data', self.data, flag, value)
            self.assertEqual(code, 1, value)
        self.assertFalse((self.data / 'backups').exists())
        self.assertEqual(os.listdir(real), [])

        # Data directory symlink and database symlink.
        (self.root / 'data-link').symlink_to(self.data)
        self.assertEqual(run('backup', '--data', self.root / 'data-link', '--dest', self.dest)[0], 1)
        other = self.root / 'other'
        other.mkdir(mode=0o700)
        os.symlink(self.db, other / 'forge.sqlite3')
        code, _, err = run('backup', '--data', other, '--dest', self.dest)
        self.assertEqual(code, 1)
        self.assertIn('enlace simbólico', err)
        # Shared destination directory is refused, not chmod-ed.
        shared = self.root / 'shared'
        shared.mkdir()
        os.chmod(shared, 0o755)
        self.assertEqual(run('backup', '--data', self.data, '--dest', shared)[0], 1)
        self.assertEqual(stat.S_IMODE(os.stat(shared).st_mode), 0o755)
        self.assertEqual(os.listdir(shared), [])
        # Verify refuses a symlinked backup file.
        self.assertEqual(run('backup', '--data', self.data, '--dest', self.dest)[0], 0)
        [copy] = self.backups()
        os.symlink(copy, self.root / 'copy-link.sqlite3')
        self.assertEqual(run('verify', self.root / 'copy-link.sqlite3')[0], 1)

    def test_retention_only_deletes_generated_files(self):
        self.dest.mkdir(mode=0o700)
        stamps = ['20260101T00000%dZ' % i for i in range(5)]
        for s in stamps:
            for name in ('forge-%s.sqlite3' % s, 'forge-%s.controller.json' % s):
                (self.dest / name).write_text('old')
        keepers = ['notes.txt', 'forge-20250101T000000Z.sqlite3.bak', 'forge-latest.sqlite3']
        for name in keepers:
            (self.dest / name).write_text('keep')
        outside = self.root / 'outside.sqlite3'
        outside.write_text('outside')
        os.symlink(outside, self.dest / 'forge-20200101T000000Z.sqlite3')  # Oldest name, but a symlink.
        code, out, err = run('backup', '--data', self.data, '--dest', self.dest, '--keep', 2)
        self.assertEqual(code, 0, err)
        names = set(os.listdir(self.dest))
        generated = sorted(n for n in names if backup.NAME.fullmatch(n) and not os.path.islink(self.dest / n))
        self.assertEqual(len(generated), 2)
        self.assertEqual(generated[0], 'forge-%s.sqlite3' % stamps[-1])
        self.assertIn('forge-%s.controller.json' % stamps[-1], names)
        self.assertNotIn('forge-%s.controller.json' % stamps[0], names)
        for name in keepers + ['forge-20200101T000000Z.sqlite3']:
            self.assertIn(name, names)
        self.assertEqual(outside.read_text(), 'outside')
        for bad in (0, -1, 10_000):
            self.assertEqual(run('backup', '--data', self.data, '--dest', self.dest, '--keep', bad)[0], 1)

    def test_command_line_entry_point(self):
        proc = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts' / 'backup.py'), 'backup',
                               '--data', str(self.data), '--dest', str(self.dest)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('Copia creada', proc.stdout)
        self.assertEqual(len(self.backups()), 1)


if __name__ == '__main__':
    unittest.main()
