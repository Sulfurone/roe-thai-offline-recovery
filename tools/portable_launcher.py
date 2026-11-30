"""Check and start a local Thai ROE portable deployment."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree


LEGACY_ACE_SHA256 = '0b447db0a0e74bc29d9c2e48b5b219ef23013f9167e1155374228221195a0a34'
TESSAFE_SHA256 = '836db10fac5c31fbb9cfa44a9a80a788fc229f4521641a247cf1e96099db788f'


def check_driver_events():
    """Report recent Code Integrity records for TesSafe and ACE-BASE."""
    channel = 'Microsoft-Windows-CodeIntegrity/Operational'
    query = '*[System[TimeCreated[timediff(@SystemTime) <= 86400000]]]'
    try:
        result = subprocess.run(
            ['wevtutil.exe', 'qe', channel, f'/q:{query}', '/rd:true', '/c:400',
             '/f:xml', '/e:Events', '/uni:true'],
            capture_output=True, check=True, timeout=10)
        events = ElementTree.fromstring(result.stdout) if result.stdout else ()
    except (OSError, subprocess.SubprocessError, ElementTree.ParseError):
        print('CLIENT DRIVER: Windows Code Integrity log unavailable. See the troubleshooting guide.')
        return

    drivers = ('TesSafe.sys', 'ACE-BASE.sys')
    event_counts = dict.fromkeys(drivers, 0)
    names = re.compile(r'(?<![\w.\-])(?:TesSafe\.sys|ACE-BASE\.sys)(?![\w.\-])', re.IGNORECASE)
    canonical_names = {driver.lower(): driver for driver in drivers}
    for event in events:
        matches = {canonical_names[match.lower()]
                   for node in event.iter()
                   for value in (node.text, *node.attrib.values()) if value
                   for match in names.findall(value)}
        if not matches:
            continue
        event_id = event.findtext('./{*}System/{*}EventID', '?')
        stamp = event.find('./{*}System/{*}TimeCreated')
        time_utc = stamp.get('SystemTime', '?') if stamp is not None else '?'
        reason = ' Driver did not meet HVCI (Memory Integrity) policy.' if event_id == '3111' else ''
        for driver in drivers:
            if driver in matches and event_counts[driver] < 3:
                print(f'CLIENT DRIVER: {driver}, Code Integrity event {event_id} at {time_utc} (UTC).{reason}')
                event_counts[driver] += 1
        if all(count == 3 for count in event_counts.values()):
            break
    for driver, count in event_counts.items():
        if count == 0:
            print(f'CLIENT DRIVER: No recent {driver} events found in the sampled Code Integrity log.')
    print('Driver results are from the Windows event log. File verification does not test driver loading.')


def file_digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def write_driver_file(path, data):
    with NamedTemporaryFile(dir=path.parent, prefix='.roe-ace-', delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            temporary.replace(path)
        finally:
            output.close()
            temporary.unlink(missing_ok=True)


def read_driver_file(path):
    if path.is_symlink():
        raise ValueError(f'Expected a regular game driver file: {path}')
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def restore_legacy_driver_backup(game):
    """Undo a verified backup from an older launcher after the client exits."""
    target = game / 'TesSafe.sys'
    backup = game / 'TesSafe.sys.roe-ace-backup'
    original = read_driver_file(backup)
    if original is None:
        return
    if original and hashlib.sha256(original).hexdigest() != TESSAFE_SHA256:
        raise ValueError(f'Unrecognized ACE compatibility backup: {backup}')
    current = read_driver_file(target)
    current_digest = hashlib.sha256(current).hexdigest() if current is not None else None
    if current_digest not in (None, LEGACY_ACE_SHA256, TESSAFE_SHA256):
        raise ValueError(f'The game driver changed during ACE compatibility. Backup kept at: {backup}')
    if original and current != original:
        write_driver_file(target, original)
    elif not original and current_digest == LEGACY_ACE_SHA256:
        target.unlink()
    backup.unlink()
    print('Restored the original game driver from a legacy launcher backup.', flush=True)


def check_client_engine(engine, original_digest, observer):
    clean_install = ('With the game closed, rename the existing 32838 folder and '
                     'extract a fresh 32838 from roe_tai.zip into the package folder.')
    actual = file_digest(engine)
    if actual != original_digest:
        if actual == file_digest(observer.built):
            detail = 'DataEngine.dll is the bundled position observer left by a previous session.'
        else:
            detail = 'DataEngine.dll has an unexpected SHA-256 for this Thai client.'
        raise ValueError(
            f'{detail}\n'
            f'File: {engine}\n'
            f'Expected: {original_digest}\n'
            f'Found:    {actual}\n'
            f'{clean_install}')
    if observer.copy.exists() or observer.config.exists():
        raise ValueError(
            'The client has its original DataEngine.dll and leftover position observer files.\n'
            f'Client folder: {engine.parent}\n'
            f'{clean_install}')


@contextmanager
def installation_lock(root):
    import msvcrt

    log_dir = root / 'recovery' / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    with (log_dir / '.portable-launch.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise ValueError('Another ROE launcher is already running.') from error
        yield


def find_client(root):
    adjacent = root.parent / '32838'
    candidates = (adjacent, root / '32838', root.parent / 'ROE-Thai-Offline' / '32838')
    return next((path for path in candidates if (path / 'Europa_Client.exe').is_file()), adjacent)


def service_arguments(arguments, game, *, launcher_control=False, initial_hour=None):
    arguments = list(arguments)
    if launcher_control:
        arguments = [arg for arg in arguments if arg not in
                     ('--ingame-overlay', '--ingame-menu-collapsed', '--launcher-control')]
        arguments.append('--launcher-control')
    if '--world-collision-archives' in arguments:
        arguments[arguments.index('--world-collision-archives') + 1] = str(game / 'SFC')
    if initial_hour is not None:
        if '--environment-hour' in arguments:
            arguments[arguments.index('--environment-hour') + 1] = str(initial_hour)
        else:
            arguments.extend(('--environment-hour', str(initial_hour)))
    return [*arguments, '--game-client-dir', str(game)]


def check_installation(root, manifest, *, verify_all):
    game = find_client(root)
    recovery = root / 'recovery'
    sys.path.insert(0, str(recovery))
    from self_position import (ORIGINAL_SHA, PositionInstallation, game_stopped,
                               recover_previous, verify_built, verify_proxy)
    from scarh_sound import restore_scarh_table

    if verify_all:
        for relative, digest in manifest['files'].items():
            path = root / relative
            if not path.is_file() or file_digest(path) != digest:
                raise ValueError(f'Package file missing or changed: {relative}')
        import tkinter
        from tpdu import decrypt, encrypt
        if tkinter.Tcl().eval('info patchlevel').split('.')[:2] != ['8', '6']:
            raise ValueError('Bundled Tcl/Tk did not load')
        key, sample = bytes(16), b'ROE portable check'
        if decrypt(encrypt(sample, key), key) != sample:
            raise ValueError('Bundled AES round trip failed')

    executable, engine = game / 'Europa_Client.exe', game / 'DataEngine.dll'
    if not executable.is_file() or not engine.is_file() or not (game / 'SFC').is_dir():
        raise ValueError(f'Put the complete Thai 0.2.15.5 client here: {game}')
    if file_digest(executable) != manifest['client_sha256']:
        raise ValueError('Wrong Europa_Client.exe. Use the original Thai 0.2.15.5 client.')
    if not game_stopped():
        raise ValueError('Close the running Ring of Elysium client before starting another session.')
    if restore_scarh_table(game):
        print('已恢复原版 TableBin.sfc。 Restored the original Thai table archive.', flush=True)
    restore_legacy_driver_backup(game)
    recover_previous(game, recovery / 'private/self-position')
    observer = PositionInstallation(game, recovery / 'private/self-position/check')
    verify_built(observer.built)
    check_client_engine(engine, ORIGINAL_SHA, observer)
    if verify_all:
        verify_proxy(engine.read_bytes(), observer.built.read_bytes())
        missing = [name for name in manifest['client_archives'] if not (game / 'SFC' / name).is_file()]
        if missing:
            raise ValueError(f'Missing {len(missing)} Thai client archives, including {missing[0]}')
    return game


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Verify the package and client without starting a game')
    parser.add_argument('--stop-on-stdin-close', action='store_true',
                        help='End the server session when the desktop launcher closes its input pipe')
    parser.add_argument('--launcher-control', action='store_true',
                        help='Keep the control menu inside the desktop launcher')
    parser.add_argument('--initial-hour', type=int, choices=range(24),
                        help='Set the hour at the start of the first match')
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    try:
        with installation_lock(root):
            manifest = json.loads((root / 'portable-manifest.json').read_text(encoding='utf-8'))
            game = check_installation(root, manifest, verify_all=args.check)
            if args.check:
                print('PASS: portable runtime, game build, archives, and position observer.', flush=True)
                return 0
            from tools.disable_console_quick_edit import main as disable_quick_edit

            disable_quick_edit()
            print('Loading the Thai map and collisions. The game will open after preload.', flush=True)
            env = {key: value for key, value in os.environ.items() if not key.upper().startswith('PYTHON')}
            env.update(PYTHONNOUSERSITE='1', PYTHONUTF8='1', PYTHONUNBUFFERED='1')
            command = [sys.executable, '-B', 'local_server.py',
                       *service_arguments(manifest['service_args'], game, launcher_control=args.launcher_control,
                                          initial_hour=args.initial_hour)]
            if args.stop_on_stdin_close:
                command.append('--stop-on-stdin-close')
            return subprocess.call(command, cwd=root / 'recovery', env=env,
                                   stdin=sys.stdin if args.stop_on_stdin_close else None)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f'ROE: {error}', file=sys.stderr, flush=True)
        return 1
    finally:
        if args.check:
            check_driver_events()


if __name__ == '__main__':
    sys.exit(main())
