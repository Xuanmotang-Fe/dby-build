#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Produce build/verified-root-os-xnu-bundle/libVerifiedRootProbe.a from the two original root windows.

CONFIG_XNU_VERIFIED_ROOT_ARCHIVE (configs/dby_w09_defconfig) names an archive that no recipe in this
repository, in the core or in any selected feed produces: the format-1 tree carried it in from a
macOS-only private generator, which is why board.toml recorded the official recipe as unbuildable
here. Its inputs are public, though, and they are the two windows this board already boots from:

    OS          the whole raw disk of the IPSW's OS member, 6,077,580,800 bytes
    SystemOS    the Cryptex1,SystemOS member itself, a raw disk of 3,303,014,400 bytes

so this recipe builds the archive in the tree instead of shipping a copy:

    1. the OS and Cryptex1,SystemOS disk images of the IPSW (out/ipsw/<build>/), the OS one reduced
       to its raw disk because that member is a UDIF image and the tools below read a plain image of
       exactly the window's size. The SystemOS member has no UDIF trailer, so it is its own raw disk
       (scripts/unixnu/udif.py) and is used in place.
    2. the owner key pair and the host verifier, made by the kit's own tests/check.py into
       build/verified-root-host/ - the one place the owner key of a build tree lives
    3. per window, the kit's tools: tools/manifest.py signs an ordered 4 KiB hash table of the whole
       image, tools/verify_image.py authenticates that signature and every block with the compiled C
       provider (src/verified_root.c + tests/openssl_provider.c) and writes
       build/verified-root-<window>/verification.json
    4. the sample identity the probe embeds: verify_image.py does not record where its samples came
       from, and scripts/build-verified-root-probe.py reads actual_sample_indices,
       actual_sample_lengths and build/verified-root-os/original-samples.bin, so they are written here
    5. the core's own scripts/build-verified-root-probe.py --component os --include-systemos, which
       replays the bsd_init.o compile record to cross-build the probe and writes the bundle
    6. build/verified-root-os-xnu-bundle/archive.json, the record of what went into the archive

and it removes the copies it made as soon as each window's policy is signed (--keep-volumes keeps
them): the unsigned window is dead weight from then on, and the runner has to carry the kernel link
that this bundle adds 73 MiB to.

Both windows must carry the volume UUID the kernel will look for, because that is how the block
driver decides which of the two policies describes the media it was asked about
(drivers/VirtioMmioBlock NativeVirtioBlock.cpp authenticatesVolume). Nothing is written down here:
each UUID is read from the image itself and then checked against the source that decides it - for the
OS window the profile's [root] os_volume_uuid (exported as UNIXNU_ROOT_OS_UUID) and the record's
[payload.adt] root_match_volume_uuid, which is what the device tree matches the root media on; for
SystemOS the UUID the kernel compiled as XNU_OWNER_CACHE_VOLUME_UUID ([root] systemos_volume_uuid
through UNIXNU_ROOT_SYSTEMOS_UUID, else the default in patches/xnu/offline-owner-systemos-mount.patch).
A disagreement stops the build with both values named.

The compile record is sanitised before the probe is built and restored afterwards: the kernel's
record carries the warning set of an XNU object, and the official archive builders strip every -W
from a record for exactly this reason (scripts/build-arm-driver.py:82). The probe's own -Werror then
applies to the default warnings of its three units, which is the set upstream builds it with.

Usage:
  python3 scripts/build-verified-root-policy.py                      # inside an archive step
  python3 scripts/build-verified-root-policy.py --os-image os.raw --systemos-image systemos.raw
"""
import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tomllib
import uuid
from pathlib import Path

TREE = Path(__file__).resolve().parents[1]
KIT = TREE / 'kits/VerifiedRoot'
HOST = TREE / 'build/verified-root-host'
BUNDLE = TREE / 'build/verified-root-os-xnu-bundle'
ARCHIVE = BUNDLE / 'libVerifiedRootProbe.a'
VOLUMES = TREE / 'build/verified-root-volumes'
RECORD = TREE / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/bsd/DEVELOPMENT/bsd_init.o.json'

BLOCK = 4096
CHUNK = 8 << 20

# The identities the probe requires of the two policies; anything else is refused there (the image
# sha256 and block count are the constants of scripts/build-verified-root-probe.py:31-33).
WINDOWS = {
    'os': dict(component='OS', image_bytes=6077580800, blocks=1483785,
               sha256='e5634d04a8ac35f024845f583394e0a35deb26a04cb0c00286a8674e25a9a4f2',
               uuid_variable='UNIXNU_ROOT_OS_UUID'),
    'systemos': dict(component='Cryptex1,SystemOS', image_bytes=3303014400, blocks=806400,
                     sha256='b4908cde41d23e6bc05e6af51a2c9eeb00cf0f863a6a18b1600c96a3fd70414f',
                     uuid_variable='UNIXNU_ROOT_SYSTEMOS_UUID'),
}

# The kernel's own default for the cache volume, used only when the tree carries no patch to read it from.
CACHE_VOLUME_UUID_FALLBACK = '8846FE78-2910-4297-AF97-D59BB6F8FC16'


def log(message):
    print(f'verified-root: {message}', flush=True)


def run(command, what, env=None):
    """Run a tool this recipe cannot do without, and print what it said so the run log carries it."""
    log(what)
    print('+ ' + ' '.join(str(part) for part in command), flush=True)
    result = subprocess.run([str(part) for part in command], cwd=str(TREE),
                            env=env, capture_output=True, text=True)
    for line in (result.stdout or '').splitlines():
        print('  ' + line, flush=True)
    for line in (result.stderr or '').splitlines():
        print('  ! ' + line, flush=True)
    if result.returncode:
        raise SystemExit(f'{what}: exit {result.returncode}')
    return result


def openssl_prefix():
    """The OpenSSL 3 the kit's host verifier links against; brew --prefix, never a host path here."""
    def usable(prefix):
        return (prefix / 'include/openssl/evp.h').is_file() and (prefix / 'lib').is_dir()

    try:
        prefix = Path(subprocess.check_output(['brew', '--prefix', 'openssl@3'], text=True,
                                              stderr=subprocess.DEVNULL).strip())
        if usable(prefix):
            return prefix
    except (OSError, subprocess.CalledProcessError):
        pass
    log('OpenSSL 3 is not installed; installing it with Homebrew (the host verifier links it)')
    subprocess.run(['brew', 'install', 'openssl@3'], check=True)
    prefix = Path(subprocess.check_output(['brew', '--prefix', 'openssl@3'], text=True).strip())
    if not usable(prefix):
        raise SystemExit(f'{prefix} has no OpenSSL 3 headers or library')
    return prefix


def tools_env():
    """PATH with the Homebrew OpenSSL 3 first: one libcrypto signs the policy and verifies it."""
    prefix = openssl_prefix()
    env = dict(os.environ)
    env['PATH'] = os.pathsep.join([str(prefix / 'bin'), env.get('PATH', '')])
    return env


def core_root():
    """The core checkout this tree belongs to (out/<device>/<profile>/<config>/tree inside it)."""
    for parent in TREE.parents:
        if (parent / 'unixnu').is_file() and (parent / 'scripts/unixnu/ipsw.py').is_file():
            return parent
    raise SystemExit(f'cannot find the UniXNU core above {TREE}')


def ipsw_cache():
    """out/ipsw/<build> of the core checkout: where the IPSW members this board uses are cached."""
    root = core_root() / 'out/ipsw'
    cache = [path for path in sorted(root.glob('*')) if path.is_dir()] if root.is_dir() else []
    if not cache:
        raise SystemExit(f'no IPSW cache under {root}; run "unixnu ipsw fetch" first')
    return cache


def cached_member(component):
    """A member the official ipsw step already extracted, recognised by its own .json record."""
    for directory in ipsw_cache():
        for record in directory.glob('*.json'):
            try:
                data = json.loads(record.read_text())
            except (OSError, ValueError):
                continue
            if data.get('component') != component:
                continue
            member = record.with_suffix('')
            if member.is_file() and member.stat().st_size == data.get('size'):
                return member
    return None


def fetch_member(component):
    """Extract one more IPSW member through the core's own command, which checks the profile's pins."""
    device = os.environ.get('UNIXNU_DEVICE')
    if not device:
        raise SystemExit(f'{component} is not in the IPSW cache and UNIXNU_DEVICE is unset, so the '
                         'member cannot be fetched')
    result = run([sys.executable, core_root() / 'unixnu', 'ipsw', '-D', device, 'fetch', component],
                 f'ipsw fetch {component}')
    for line in reversed(result.stdout.splitlines()):
        candidate = Path(line.strip())
        if candidate.is_file():
            return candidate
    raise SystemExit(f'unixnu ipsw fetch {component} printed no extracted path')


def member(component, override):
    """The member's path and whether this recipe had to download it itself."""
    if override:
        path = Path(override).expanduser().resolve()
        if not path.is_file():
            raise SystemExit(f'{path}: not a file')
        return path, False
    cached = cached_member(component)
    if cached:
        return cached, False
    return fetch_member(component), True


def free_mib(path):
    return shutil.disk_usage(path).free >> 20


def is_udif(path):
    with path.open('rb') as stream:
        stream.seek(0, 2)
        length = stream.tell()
        if length < 512:
            return False
        stream.seek(length - 512)
        return stream.read(4) == b'koly'


def raw_size(dmg):
    result = subprocess.run(['hdiutil', 'imageinfo', '-plist', str(dmg)], capture_output=True)
    if result.returncode:
        raise SystemExit(f'hdiutil imageinfo {dmg}: {result.stderr.decode("utf-8", "replace").strip()[-400:]}')
    return plistlib.loads(result.stdout)['Size Information']['Total Bytes']


def attach(dmg):
    result = subprocess.run(['hdiutil', 'attach', '-nomount', '-readonly', '-noverify', '-noautofsck', str(dmg)],
                            capture_output=True, text=True)
    if result.returncode:
        raise SystemExit(f'hdiutil attach {dmg}: {result.stderr.strip()[-400:]}')
    for line in result.stdout.splitlines():
        match = re.match(r'(/dev/disk\d+)\s', line)
        if match:
            return match.group(1)
    raise SystemExit(f'hdiutil attach {dmg} printed no disk device')


class Sink:
    """A raw disk as it streams: its sha256, its APFS volume identities and, optionally, a copy."""

    def __init__(self, destination=None):
        self.digest = hashlib.sha256()
        self.volumes = {}
        self.bytes = 0
        self.destination = destination
        self.target = None
        self.carry = b''
        self.seen = set()

    def __enter__(self):
        if self.destination:
            self.destination.parent.mkdir(parents=True, exist_ok=True)
            self.target = self.destination.open('wb')
        return self

    def __exit__(self, *exception):
        if self.target:
            # A zero run was written as a hole; the size still has to be the window's.
            self.target.truncate(self.bytes)
            self.target.close()

    def feed(self, data):
        self.digest.update(data)
        self.scan(data)
        if self.target:
            # A hole instead of a zero run: manifest.py and verify_image.py read the same zeros, and
            # the runner's disk has to carry the kernel too.
            if data == bytes(len(data)):
                self.target.seek(len(data), 1)
            else:
                self.target.write(data)
        self.bytes += len(data)

    def scan(self, data):
        """The APFS volume superblocks of the stream: magic 'APSB' at a 512-byte-aligned block's +32.

        The window is a whole disk image, not a bare container, so the blocks of the container are
        only sector-aligned (the OS window carries a GPT and its container starts at LBA 34); the
        object type at block+24 pins 'APSB' down to an actual volume superblock.
        """
        window = self.carry + data
        base = self.bytes - len(self.carry)
        start = 0
        while True:
            at = window.find(b'APSB', start)
            if at < 0:
                break
            start = at + 1
            block = at - 32
            if block < 0 or (base + at) % 512 != 32 or block + 256 > len(window):
                continue
            if struct.unpack_from('<I', window, block + 24)[0] & 0xFFFF != 0x0D:
                continue
            if base + block in self.seen:
                continue
            self.seen.add(base + block)
            identity = str(uuid.UUID(bytes=bytes(window[block + 240:block + 256]))).upper()
            self.volumes[identity] = self.volumes.get(identity, 0) + 1
        self.carry = window[-BLOCK:]


def read_file(image, sink):
    with image.open('rb') as stream:
        while chunk := stream.read(CHUNK):
            sink.feed(chunk)


def read_udif(image, sink):
    """The raw disk hdiutil exposes as /dev/rdiskN, streamed: what udif.py gives on other hosts."""
    size = raw_size(image)
    # The window is a whole number of 512-byte sectors, not of 4 KiB blocks: the OS window ends with
    # a 1,536-byte tail (1,483,785 blocks for 6,077,580,800 bytes), and the manifest's last block is
    # that short one. The stream scan below only needs sector alignment.
    if size % 512:
        raise SystemExit(f'{image}: raw disk of {size} bytes is not a whole number of 512-byte sectors')
    device = attach(image)
    try:
        raw = device.replace('/dev/disk', '/dev/rdisk')
        done = 0
        with open(raw, 'rb', buffering=0) as stream:
            while done < size:
                wanted = min(CHUNK, size - done)
                data = b''
                # A raw device may answer a read with fewer bytes than asked for; the window's
                # digest is only right when every byte of it arrives.
                while len(data) < wanted:
                    piece = stream.read(wanted - len(data))
                    if not piece:
                        raise SystemExit(f'{raw}: end of device at {done} of {size} bytes')
                    data += piece
                sink.feed(data)
                done += len(data)
    finally:
        subprocess.run(['hdiutil', 'detach', device], capture_output=True)


def cache_volume_uuid():
    """The UUID the kernel compiled for the SystemOS cache volume, from the patch that defines it."""
    for parent in TREE.parents:
        patch = parent / 'patches/xnu/offline-owner-systemos-mount.patch'
        if patch.is_file():
            match = re.search(r'#define\s+XNU_OWNER_CACHE_VOLUME_UUID\s+"([0-9A-Fa-f-]{36})"',
                              patch.read_text(encoding='utf-8', errors='replace'))
            if match:
                return match.group(1).upper(), str(patch)
            break
    return CACHE_VOLUME_UUID_FALLBACK, None


def record_os_uuid():
    """[payload.adt] root_match_volume_uuid: the volume the device tree matches this board's root media on."""
    device = os.environ.get('UNIXNU_DEVICE')
    if not device:
        return None, None
    board = Path(device) / 'board.toml'
    if not board.is_file():
        return None, None
    try:
        value = tomllib.loads(board.read_text(encoding='utf-8')).get('payload', {}) \
            .get('adt', {}).get('root_match_volume_uuid')
    except (OSError, tomllib.TOMLDecodeError):
        return None, None
    return (str(uuid.UUID(value)).upper(), str(board)) if value else (None, None)


def window_uuid(name, observed_volumes, override):
    """The volume identity a window's policy has to sign: read from the image, checked against its source."""
    if len(observed_volumes) != 1:
        raise SystemExit(f'{name}: the image holds {len(observed_volumes)} APFS volumes '
                         f'({", ".join(sorted(observed_volumes)) or "none"}); a policy signs one')
    observed = next(iter(observed_volumes))
    expected, source = None, None
    if override:
        expected, source = str(uuid.UUID(override)).upper(), '--' + name + '-volume-uuid'
    elif os.environ.get(WINDOWS[name]['uuid_variable']):
        expected = str(uuid.UUID(os.environ[WINDOWS[name]['uuid_variable']])).upper()
        source = WINDOWS[name]['uuid_variable']
    elif name == 'os':
        expected, source = record_os_uuid()
    else:
        expected, source = cache_volume_uuid()
    if expected and expected != observed:
        raise SystemExit(f'{name}: the image belongs to volume {observed}, but {source} says the '
                         f'kernel will look for {expected}; neither value is used until they agree')
    log(f'{name}: volume {observed} (from the image'
        + (f', confirmed by {source}' if source else ', with no expected value to compare') + ')')
    return observed


def sanitise_record():
    """Strip the XNU warning set from the bsd_init.o record, as the official archive builders do."""
    if not RECORD.is_file():
        raise SystemExit(f'{RECORD} is missing; the probe replays it and only the kernel bootstrap pass makes it')
    original = RECORD.read_bytes()
    record = json.loads(original.decode().strip().rstrip(','))
    kept, dropped, index, arguments = [], [], 0, record['arguments']
    while index < len(arguments):
        value = arguments[index]
        if value == '-Xclang' and index + 1 < len(arguments) and arguments[index + 1].startswith('-W'):
            dropped += [value, arguments[index + 1]]
            index += 2
            continue
        # -Wa/-Wl/-Wp are assembler, linker and preprocessor options, not warnings.
        if value.startswith('-W') and not value.startswith(('-Wa', '-Wl', '-Wp')):
            dropped.append(value)
            index += 1
            continue
        kept.append(value)
        index += 1
    record['arguments'] = kept
    RECORD.write_text(json.dumps(record) + '\n')
    log(f'compile record: dropped {len(dropped)} warning flags from bsd_init.o'
        + (f' ({", ".join(dropped[:8])}{", ..." if len(dropped) > 8 else ""})' if dropped else ''))
    return original


def build_host():
    """The owner key pair and the host verifier, made by the kit's own check."""
    run([sys.executable, KIT / 'tests/check.py', '--output', HOST, '--openssl-prefix', openssl_prefix()],
        'kits/VerifiedRoot/tests/check.py (owner key pair and host verifier)', env=tools_env())
    for needed in (HOST / 'keys/owner.pem', HOST / 'keys/owner-public.pem', HOST / 'verified-root.dylib'):
        if not needed.is_file():
            raise SystemExit(f'{needed} is missing after tests/check.py; the kit does not build as expected')


def write_samples(image, blocks, image_bytes, destination):
    """The four blocks the probe embeds, the last with the exact length of a short final block."""
    indices = [0, 1, blocks // 2, blocks - 1]
    lengths = [BLOCK] * (len(indices) - 1) + [image_bytes - (blocks - 1) * BLOCK]
    with image.open('rb') as stream, destination.open('wb') as target:
        for index, length in zip(indices, lengths):
            stream.seek(index * BLOCK)
            data = stream.read(length)
            if len(data) != length:
                raise SystemExit(f'{image}: block {index} is short of its {length} bytes')
            target.write(data)
    return indices, lengths


def policy(name, image, env):
    """One window: sign its hash table, prove it with the C provider, add the probe's sample identity."""
    spec = WINDOWS[name]
    work = TREE / f'build/verified-root-{name}'
    shutil.rmtree(work, ignore_errors=True)
    keys = HOST / 'keys'
    run([sys.executable, KIT / 'tools/manifest.py', '--image', image,
         '--private-key', keys / 'owner.pem', '--public-key', keys / 'owner-public.pem',
         '--volume-uuid', spec['uuid'], '--generation', '1', '--output', work],
        f'{name}: sign the 4 KiB hash table of the window', env=env)
    run([sys.executable, KIT / 'tools/verify_image.py', '--library', HOST / 'verified-root.dylib',
         '--manifest', work / 'manifest.bin', '--trusted-key', work / 'trusted-key.bin',
         '--image', image, '--volume-uuid', spec['uuid'], '--minimum-generation', '1',
         '--output', work / 'verification.json'],
        f'{name}: verify the signature and every block with the C provider', env=env)
    record = json.loads((work / 'verification.json').read_text())
    envelope = (work / 'manifest.bin').read_bytes()
    if (record['volume_uuid'] != spec['uuid'] or record['blocks_verified'] != spec['blocks']
            or record['image_sha256'] != spec['sha256']
            or not record['real_c_signature_and_block_verification']
            or envelope[56:88].hex() != spec['sha256']
            or len(envelope) != 544 + 32 * record['blocks_verified']):
        raise SystemExit(f'{name}: the signed manifest does not describe {image} (report '
                         f'{record["volume_uuid"]} {record["image_sha256"]} {record["blocks_verified"]} blocks)')
    indices, lengths = write_samples(image, record['blocks_verified'], spec['image_bytes'],
                                     work / 'original-samples.bin')
    record['actual_sample_indices'] = indices
    record['actual_sample_lengths'] = lengths
    (work / 'verification.json').write_text(json.dumps(record, indent=2) + '\n')
    log(f'{name}: {record["blocks_verified"]} blocks, image {record["image_sha256"]}, '
        f'anchor {record["trusted_key_sha256"][:16]}, samples {indices} {lengths}')
    return {'verification': record, 'manifest_bytes': len(envelope)}


def build_probe():
    """The core's own recipe: cross-build the probe against the sanitised bsd_init.o record."""
    original = sanitise_record()
    try:
        run([sys.executable, TREE / 'scripts/build-verified-root-probe.py',
             '--component', 'os', '--include-systemos'], 'build-verified-root-probe.py (the bundle)')
    finally:
        RECORD.write_bytes(original)
    if not ARCHIVE.is_file():
        raise SystemExit(f'{ARCHIVE} was not produced; the archive gate would still stop the link')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--os-image', type=Path, help='raw OS window, instead of the IPSW member')
    parser.add_argument('--systemos-image', type=Path, help='raw SystemOS window, instead of the IPSW member')
    parser.add_argument('--os-volume-uuid', help='OS volume UUID, when the tree cannot supply the record value')
    parser.add_argument('--systemos-volume-uuid', help='SystemOS volume UUID, as above')
    parser.add_argument('--keep-volumes', action='store_true',
                        help='keep the extracted raw windows under build/verified-root-volumes/')
    parser.add_argument('--keep-ipsw-members', action='store_true',
                        help='keep an IPSW member this recipe downloaded itself after its policy is signed')
    args = parser.parse_args()
    if shutil.which('hdiutil') is None:
        raise SystemExit('the OS member is a UDIF image and this recipe reads it with macOS hdiutil')
    overrides = {'os': args.os_volume_uuid, 'systemos': args.systemos_volume_uuid}
    env = tools_env()
    VOLUMES.mkdir(parents=True, exist_ok=True)
    log(f'free space {free_mib(TREE)} MiB before the two windows')
    build_host()
    observed = {}
    # The smaller window first, and each window's bytes are dropped as soon as its policy is signed:
    # the runner has to carry the kernel link, whose policy data alone is 73 MiB in the image.
    for name in ('systemos', 'os'):
        spec = WINDOWS[name]
        source, downloaded = member(spec['component'], getattr(args, f'{name}_image'))
        log(f'{name}: {spec["component"]} at {source} ({source.stat().st_size} bytes)')
        udif = is_udif(source)
        destination = VOLUMES / f'{name}.raw' if udif else source
        if udif:
            log(f'{name}: the member is a UDIF image, reading its raw disk into {destination}')
        else:
            log(f'{name}: the member is already a raw disk, hashing it in place')
        sink = Sink(destination if udif else None)
        with sink:
            (read_udif if udif else read_file)(source, sink)
        if sink.bytes != spec['image_bytes']:
            raise SystemExit(f'{name}: the raw image is {sink.bytes} bytes and the policy has to '
                             f'describe {spec["image_bytes"]}')
        if sink.digest.hexdigest() != spec['sha256']:
            raise SystemExit(f'{name}: the raw image sha256 {sink.digest.hexdigest()} is not the '
                             f'{spec["sha256"]} this board was qualified against')
        spec['uuid'] = window_uuid(name, sink.volumes, overrides[name])
        observed[name] = policy(name, destination, env)
        log(f'free space {free_mib(TREE)} MiB after the {name} policy')
        if args.keep_volumes:
            continue
        if destination != source and destination.is_file():
            destination.unlink()
            log(f'{name}: removed the extracted raw window {destination.name}')
        if downloaded and not args.keep_ipsw_members and source.is_file():
            source.unlink()
            log(f'{name}: removed the member this recipe downloaded ({source.name})')
    build_probe()

    digest = hashlib.sha256()
    with ARCHIVE.open('rb') as stream:
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
    record = {
        'link_only_stub': False,
        'verified_root_policy_count': 2,
        'archive': str(ARCHIVE),
        'archive_bytes': ARCHIVE.stat().st_size,
        'archive_sha256': digest.hexdigest(),
        'anchor_sha256': hashlib.sha256((TREE / 'build/verified-root-os/trusted-key.bin').read_bytes()).hexdigest(),
        'policies': [dict(name=name, image_bytes=WINDOWS[name]['image_bytes'],
                          image_sha256=WINDOWS[name]['sha256'], blocks=WINDOWS[name]['blocks'],
                          volume_uuid=WINDOWS[name]['uuid'],
                          manifest_bytes=observed[name]['manifest_bytes'])
                     for name in ('os', 'systemos')],
        'producer': 'scripts/build-verified-root-policy.py',
        'boot_root_authenticated': False,
        'hardware_tested': False,
    }
    (BUNDLE / 'archive.json').write_text(json.dumps(record, indent=2) + '\n')
    log(f'bundle {ARCHIVE} ({record["archive_bytes"]} bytes, sha256 {record["archive_sha256"]})')
    print(json.dumps(record, indent=2), flush=True)


if __name__ == '__main__':
    main()
