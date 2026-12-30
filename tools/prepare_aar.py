#!/usr/bin/env python3
"""Add the shared Java playback processor to callback-capable AARs; never build native code."""
import argparse
import copy
from contextlib import contextmanager
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import zipfile
import zlib

try:
    import lzma
except ImportError:
    lzma = None  # Optional in Python builds; ordinary ZIP inputs still work.

ZIP_READ_ERRORS = (zlib.error, RuntimeError, EOFError) + ((lzma.LZMAError,) if lzma else ())

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'processor/src/main/java/org/webrtc/audio/CallRouteMonoMixer.java'
MARKER = 'META-INF/stream-playback-processor.json'
LICENSE = 'META-INF/LICENSE-stream-call-route-mono-mixer.txt'


def methods(data):
    """Read method names/descriptors without loading Android classes or requiring a JDK."""
    if data[:4] != b'\xca\xfe\xba\xbe':
        raise ValueError('Invalid Java class')
    at = 8
    def u2():
        nonlocal at
        value = struct.unpack_from('>H', data, at)[0]; at += 2
        return value
    count = u2(); pool = {}; index = 1
    while index < count:
        tag = data[at]; at += 1
        if tag == 1:
            size = u2(); pool[index] = data[at:at+size].decode('utf-8', errors='replace'); at += size
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18): at += 4
        elif tag in (5, 6): at += 8; index += 1
        elif tag in (7, 8, 16, 19, 20): at += 2
        elif tag == 15: at += 3
        else: raise ValueError('Unsupported class constant tag: ' + str(tag))
        index += 1
    at += 6
    interfaces = u2()
    at += 2 * interfaces
    def members():
        nonlocal at
        result = {}
        for _ in range(u2()):
            flags = u2(); name = u2(); descriptor = u2()
            result[(pool[name], pool[descriptor])] = flags
            for _ in range(u2()):
                u2(); size = struct.unpack_from('>I', data, at)[0]; at += 4 + size
        return result
    members()
    return members()


# Bounds apply before any entry is decompressed. Native payloads are streamed, not retained.
MAX_ENTRIES = 100000
MAX_ENTRY_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
MAX_CLASSES_BYTES = 256 * 1024 * 1024
MAX_COMPRESSION_RATIO = 1000
CHUNK_BYTES = 1024 * 1024


def validate_archive(archive, max_total=MAX_ARCHIVE_BYTES):
    infos = archive.infolist()
    if len(infos) > MAX_ENTRIES:
        raise ValueError('ZIP entry count exceeds the supported limit')
    names = [info.filename for info in infos]
    if len(names) != len(set(names)):
        raise ValueError('Duplicate ZIP entries are not supported')
    if sum(info.file_size for info in infos) > max_total:
        raise ValueError('ZIP uncompressed size exceeds the supported limit')
    for info in infos:
        if info.flag_bits & 1:
            raise ValueError('Encrypted ZIP entries are not supported: ' + info.filename)
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED,
                zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
            raise ValueError('Unsupported ZIP compression method: ' + str(info.compress_type))
        if info.file_size > MAX_ENTRY_BYTES:
            raise ValueError('ZIP entry size exceeds the supported limit: ' + info.filename)
        if info.file_size > max(1, info.compress_size) * MAX_COMPRESSION_RATIO:
            raise ValueError('ZIP compression ratio exceeds the supported limit: ' + info.filename)
    return set(names)


def entries(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        validate_archive(archive, MAX_CLASSES_BYTES)
        return {info.filename: archive.read(info) for info in archive.infolist()}


@contextmanager
def open_aar(path):
    if Path(path).stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError('AAR compressed size exceeds the supported limit')
    with zipfile.ZipFile(path) as archive:
        names = validate_archive(archive)
        if 'classes.jar' not in names:
            raise ValueError('Input AAR has no classes.jar')
        if archive.getinfo('classes.jar').file_size > MAX_CLASSES_BYTES:
            raise ValueError('classes.jar size exceeds the supported limit')
        yield archive


def read_classes(path):
    with open_aar(path) as archive:
        return entries(archive.read('classes.jar'))


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        for chunk in iter(lambda: source.read(CHUNK_BYTES), b''):
            digest.update(chunk)
    return digest.hexdigest()


def callback_available(classes, namespace):
    base = namespace.replace('.', '/') + '/audio/JavaAudioDeviceModule'
    builder = base + '$Builder.class'
    callback = base + '$PlaybackAudioProcessor.class'
    if builder not in classes:
        raise ValueError('Missing JavaAudioDeviceModule.Builder for namespace ' + namespace)
    setter = ('setPlaybackAudioProcessor', '(L' + base + '$PlaybackAudioProcessor;)L' + base + '$Builder;')
    builder_methods = methods(classes[builder])
    has_setter = bool(builder_methods.get(setter, 0) & 1)
    has_named_setter = any(name == "setPlaybackAudioProcessor" for name, _ in builder_methods)
    if callback not in classes and not has_named_setter:
        return False
    if callback not in classes or not has_setter or not (methods(classes[callback]).get(('process', '(Landroid/media/AudioTrack;Ljava/nio/ByteBuffer;I)V'), 0) & 1):
        raise ValueError('Incomplete playback processor API: require the matching interface and builder setter from WebRTC PR #174')
    return True


def android_jar(explicit):
    if explicit:
        path = Path(explicit)
        if path.is_file(): return path
        raise ValueError('Android API jar not found: ' + str(path))
    for key in ('ANDROID_HOME', 'ANDROID_SDK_ROOT'):
        sdk = os.environ.get(key)
        if sdk:
            candidates = []
            for jar in (Path(sdk) / 'platforms').glob('android-*/android.jar'):
                match = re.fullmatch(r'android-(\d+)(?:[.].*)?', jar.parent.name)
                if match and int(match.group(1)) >= 23:
                    candidates.append((int(match.group(1)), jar))
            if candidates: return max(candidates, key=lambda item: item[0])[1]
    raise ValueError('Callback API detected: set ANDROID_HOME, ANDROID_SDK_ROOT or --android-jar to an installed Android API 23+ android.jar')


def packed(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return out.getvalue()


def helper_entry(name, namespace):
    prefix = namespace.replace('.', '/') + '/audio/CallRouteMonoMixer'
    return name == prefix + '.class' or (name.startswith(prefix + '$') and name.endswith('.class'))


def resource_paths(namespace):
    # An app may consume the two Java namespaces together. The Android resource
    # merger also sees META-INF entries, so the repackaged variant must isolate them.
    if namespace == 'org.webrtc':
        return MARKER, LICENSE
    root = 'META-INF/' + namespace + '/'
    return root + Path(MARKER).name, root + Path(LICENSE).name


def has_jar_signatures(names):
    return any(name.upper().startswith('META-INF/')
        and name.upper().endswith(('.SF', '.RSA', '.DSA', '.EC')) for name in names)


def processor_source(namespace):
    return SOURCE.read_text().replace('package org.webrtc.audio;', 'package ' + namespace + '.audio;')


def provenance(classes, namespace):
    marker_path, _ = resource_paths(namespace)
    if marker_path not in classes:
        if any(helper_entry(name, namespace) for name in classes):
            raise ValueError('Refusing to overwrite an unmarked CallRouteMonoMixer')
        return {}
    marker = json.loads(classes[marker_path])
    if not isinstance(marker, dict) or marker.get('format') != 1 or marker.get('namespace') != namespace:
        raise ValueError('Unsupported playback processor provenance marker')
    if not isinstance(marker.get('upstream_aar_sha256'), str) or not re.fullmatch('[0-9a-f]{64}', marker['upstream_aar_sha256']):
        raise ValueError('Invalid original upstream AAR hash')
    if not isinstance(marker.get('classes'), dict):
        raise ValueError('Invalid playback processor class hashes')
    return marker


def matching_processor(classes, namespace, marker):
    _, license_path = resource_paths(namespace)
    recorded = marker.get('classes', {})
    return (marker.get('source_sha256') == hashlib.sha256(processor_source(namespace).encode()).hexdigest()
        and bool(recorded) and set(recorded) == {n for n in classes if helper_entry(n, namespace)}
        and all(hashlib.sha256(classes[n]).hexdigest() == h for n, h in recorded.items())
        and classes.get(license_path) == (ROOT / 'LICENSE').read_bytes())


def inspect_input(source, namespace):
    classes = read_classes(source)
    if not callback_available(classes, namespace):
        return 'legacy'
    return 'prepared' if matching_processor(classes, namespace, provenance(classes, namespace)) else 'supported'


def original_sha256(source, namespace):
    classes = read_classes(source)
    marker_path, _ = resource_paths(namespace)
    marker = provenance(classes, namespace) if marker_path in classes else {}
    return marker['upstream_aar_sha256'] if marker else file_sha256(source)


def verify_derived(upstream, prepared, namespace):
    marker_path, license_path = resource_paths(namespace)
    with open_aar(upstream) as original, open_aar(prepared) as final:
        if set(original.namelist()) != set(final.namelist()):
            raise ValueError('Wrapper changed upstream AAR entry names')
        for name in original.namelist():
            if name == 'classes.jar':
                continue
            if original.getinfo(name).file_size != final.getinfo(name).file_size:
                raise ValueError('Wrapper changed upstream AAR entry: ' + name)
            with original.open(name) as before, final.open(name) as after:
                while True:
                    chunk = before.read(CHUNK_BYTES)
                    if chunk != after.read(CHUNK_BYTES):
                        raise ValueError('Wrapper changed upstream AAR entry: ' + name)
                    if not chunk:
                        break
        old = entries(original.read('classes.jar')); new = entries(final.read('classes.jar'))
    if old == new:
        return  # A byte-preserving legacy input may already contain its own unrelated mixer.
    # Only wrapper-owned helper entries may differ. Never retain complete native payloads.
    def stripped(items):
        return {n: d for n, d in items.items() if n not in (marker_path, license_path) and not helper_entry(n, namespace)}
    if stripped(old) != stripped(new):
        raise ValueError('Wrapper changed upstream Java classes/resources')
    if any(helper_entry(n, namespace) for n in old) and marker_path not in old:
        raise ValueError('Unmarked upstream mixer collision')


def prepare(source, output, namespace, api_jar=None, require=False, source_output=None):
    marker_path, license_path = resource_paths(namespace)
    source = Path(source); output = Path(output)
    if source.resolve() == output.resolve():
        raise ValueError('Input and output must be different files')
    with open_aar(source) as archive:
        outer_names = archive.namelist()
        dependencies_jar = archive.read('classes.jar')
    classes = entries(dependencies_jar)
    if source_output:
        source_output = Path(source_output)
        source_output.mkdir(parents=True, exist_ok=True)
    supported = callback_available(classes, namespace)
    output.parent.mkdir(parents=True, exist_ok=True)
    if not supported:
        if require:
            raise ValueError('Playback processor API missing: use an AAR containing WebRTC PR #174')
        if source_output:
            stale = source_output / namespace.replace('.', '/') / 'audio/CallRouteMonoMixer.java'
            if stale.is_file() and stale.resolve() != SOURCE.resolve():
                stale.unlink()
        shutil.copyfile(source, output)
        print('LEGACY: callback absent; AAR copied byte-for-byte, CallRouteMonoMixer is not available')
        return False
    text = processor_source(namespace)
    old_marker = provenance(classes, namespace)
    generated = namespace.replace('.', '/') + '/audio/CallRouteMonoMixer.java'
    if source_output:
        target = source_output / generated; target.parent.mkdir(parents=True, exist_ok=True); target.write_text(text)
    if matching_processor(classes, namespace, old_marker):
        shutil.copyfile(source, output)
        print('PREPARED: matching processor already present; AAR copied byte-for-byte')
        return True
    if has_jar_signatures(outer_names):
        raise ValueError('Cannot augment a signed AAR without invalidating its signatures')
    if has_jar_signatures(classes):
        raise ValueError('Cannot augment a signed classes.jar without invalidating its signatures')
    jar = android_jar(api_jar)
    with tempfile.TemporaryDirectory(prefix='stream-playback-') as folder:
        temp = Path(folder); java = temp / generated; java.parent.mkdir(parents=True); java.write_text(text)
        dependencies = temp / 'webrtc.jar'; dependencies.write_bytes(dependencies_jar)
        compiled = temp / 'classes'; compiled.mkdir()
        sourcepath = temp / 'empty-sourcepath'; sourcepath.mkdir()
        # Platform symbols must come from Android, even if an input bundles shadowing classes.
        subprocess.run(['javac', '--release', '8', '-proc:none', '-implicit:none', '-sourcepath', str(sourcepath),
            '-classpath', os.pathsep.join(map(str, [jar, dependencies])), '-d', str(compiled), str(java)], check=True)
        additions = {p.relative_to(compiled).as_posix(): p.read_bytes() for p in compiled.rglob('*.class')}
    if not additions or not all(helper_entry(n, namespace) for n in additions):
        raise ValueError('Unexpected compiled processor classes')
    for name in list(classes):
        if helper_entry(name, namespace) or name in (marker_path, license_path):
            del classes[name]
    classes.update(additions)
    classes[license_path] = (ROOT / 'LICENSE').read_bytes()
    # Compute the expensive original-file hash only when no retained original hash exists.
    original_hash = old_marker['upstream_aar_sha256'] if old_marker else file_sha256(source)
    classes[marker_path] = (json.dumps({'format': 1, 'namespace': namespace,
        'source_sha256': hashlib.sha256(text.encode()).hexdigest(), 'upstream_aar_sha256': original_hash,
        'classes': {n: hashlib.sha256(d).hexdigest() for n, d in sorted(additions.items())}}, sort_keys=True, indent=2) + '\n').encode()
    with open_aar(source) as original, zipfile.ZipFile(output, 'w') as final:
        for info in original.infolist():
            if info.filename == 'classes.jar':
                final.writestr(copy.copy(info), packed(classes))
            else:
                with original.open(info) as incoming, final.open(copy.copy(info), 'w') as outgoing:
                    shutil.copyfileobj(incoming, outgoing, CHUNK_BYTES)
    verify_derived(source, output, namespace)
    print('PREPARED: shared ' + namespace + '.audio.CallRouteMonoMixer added; native code unchanged')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True)
    parser.add_argument('--output')
    parser.add_argument('--inspect', action='store_true', help='Print legacy, prepared (no compilation) or supported (compilation needed)')
    parser.add_argument('--original-sha256', action='store_true', help='Print the retained original upstream AAR hash')
    parser.add_argument('--namespace', required=True, choices=['org.webrtc', 'io.getstream.webrtc'])
    parser.add_argument('--android-jar')
    parser.add_argument('--source-output')
    parser.add_argument('--require-callback', action='store_true')
    parser.add_argument('--verify-upstream', help='Only verify final --input derives from this original AAR')
    args = parser.parse_args()
    if args.original_sha256:
        print(original_sha256(args.input, args.namespace))
    elif args.inspect:
        print(inspect_input(args.input, args.namespace))
    elif args.verify_upstream:
        verify_derived(args.verify_upstream, args.input, args.namespace)
    elif args.output:
        prepare(args.input, args.output, args.namespace, args.android_jar, args.require_callback, args.source_output)
    else: parser.error('--output or --verify-upstream is required')

if __name__ == '__main__':
    try: main()
    except (ValueError, OSError, KeyError, IndexError, TypeError, struct.error,
            subprocess.CalledProcessError, zipfile.BadZipFile) + ZIP_READ_ERRORS as error:
        raise SystemExit('Playback processor packaging failed: ' + str(error))
