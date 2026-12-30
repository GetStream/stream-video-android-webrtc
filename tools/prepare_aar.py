#!/usr/bin/env python3
"""Add the shared Java playback processor to callback-capable AARs; never build native code."""
import argparse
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


def entries(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError('Duplicate ZIP entries are not supported')
        return {name: archive.read(name) for name in names}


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


def verify_derived(upstream, prepared, namespace):
    marker_path, license_path = resource_paths(namespace)
    original = entries(Path(upstream).read_bytes()); final = entries(Path(prepared).read_bytes())
    if set(original) != set(final): raise ValueError('Wrapper changed upstream AAR entry names')
    for name in original:
        if name != 'classes.jar' and original[name] != final[name]:
            raise ValueError('Wrapper changed upstream AAR entry: ' + name)
    old = entries(original['classes.jar']); new = entries(final['classes.jar'])
    # Only our marked helper additions may differ; original WebRTC classes and native bytes stay exact.
    def stripped(items):
        return {n: d for n, d in items.items() if n not in (marker_path, license_path) and not helper_entry(n, namespace)}
    if stripped(old) != stripped(new): raise ValueError('Wrapper changed upstream Java classes/resources')
    if any(helper_entry(n, namespace) for n in old) and marker_path not in old:
        raise ValueError('Unmarked upstream mixer collision')


def prepare(source, output, namespace, api_jar=None, require=False, source_output=None):
    marker_path, license_path = resource_paths(namespace)
    source = Path(source); output = Path(output)
    if source.resolve() == output.resolve(): raise ValueError('Input and output must be different files')
    aar = entries(source.read_bytes())
    if 'classes.jar' not in aar: raise ValueError('Input AAR has no classes.jar')
    classes = entries(aar['classes.jar'])
    if source_output:
        source_output = Path(source_output)
        source_output.mkdir(parents=True, exist_ok=True)
    supported = callback_available(classes, namespace)
    output.parent.mkdir(parents=True, exist_ok=True)
    if not supported:
        if require: raise ValueError('Playback processor API missing: use an AAR containing WebRTC PR #174')
        # Clean only the file this task generates, never a caller-supplied directory.
        if source_output:
            stale = source_output / namespace.replace('.', '/') / 'audio/CallRouteMonoMixer.java'
            if stale.is_file() and stale.resolve() != SOURCE.resolve():
                stale.unlink()
        shutil.copyfile(source, output)
        print('LEGACY: callback absent; AAR copied byte-for-byte, CallRouteMonoMixer is not available')
        return False
    if any(helper_entry(n, namespace) for n in classes) and marker_path not in classes:
        raise ValueError('Refusing to overwrite an unmarked CallRouteMonoMixer')
    text = SOURCE.read_text().replace('package org.webrtc.audio;', 'package ' + namespace + '.audio;')
    source_hash = hashlib.sha256(text.encode()).hexdigest()
    old_marker = json.loads(classes[marker_path]) if marker_path in classes else {}
    if old_marker and (old_marker.get('format') != 1 or old_marker.get('namespace') != namespace):
        raise ValueError('Unsupported playback processor provenance marker')
    generated = namespace.replace('.', '/') + '/audio/CallRouteMonoMixer.java'
    if source_output:
        target = source_output / generated; target.parent.mkdir(parents=True, exist_ok=True); target.write_text(text)
    # A prepared input is reusable without a compiler only if its recorded source and class hashes match.
    recorded = old_marker.get('classes', {})
    if old_marker.get('source_sha256') == source_hash and recorded and set(recorded) == {n for n in classes if helper_entry(n, namespace)} and all(hashlib.sha256(classes.get(n, b'')).hexdigest() == h for n, h in recorded.items()) and classes.get(license_path) == (ROOT / 'LICENSE').read_bytes():
        shutil.copyfile(source, output)
        print('PREPARED: matching processor already present; AAR copied byte-for-byte')
        return True
    if any(n.upper().startswith("META-INF/") and n.upper().endswith((".SF", ".RSA", ".DSA", ".EC")) for n in classes):
        raise ValueError("Cannot augment a signed classes.jar without invalidating its signatures")
    jar = android_jar(api_jar)
    with tempfile.TemporaryDirectory(prefix='stream-playback-') as folder:
        temp = Path(folder); java = temp / generated; java.parent.mkdir(parents=True); java.write_text(text)
        dependencies = temp / 'webrtc.jar'; dependencies.write_bytes(aar['classes.jar'])
        compiled = temp / 'classes'; compiled.mkdir()
        subprocess.run(['javac', '--release', '8', '-proc:none', '-classpath', os.pathsep.join(map(str, [dependencies, jar])), '-d', str(compiled), str(java)], check=True)
        additions = {p.relative_to(compiled).as_posix(): p.read_bytes() for p in compiled.rglob('*.class')}
    if not additions or not all(helper_entry(n, namespace) for n in additions):
        raise ValueError('Unexpected compiled processor classes')
    for name in list(classes):
        if helper_entry(name, namespace) or name in (marker_path, license_path): del classes[name]
    classes.update(additions)
    classes[license_path] = (ROOT / 'LICENSE').read_bytes()
    classes[marker_path] = (json.dumps({'format': 1, 'namespace': namespace, 'source_sha256': source_hash, 'upstream_aar_sha256': old_marker.get('upstream_aar_sha256', hashlib.sha256(source.read_bytes()).hexdigest()), 'classes': {n: hashlib.sha256(d).hexdigest() for n, d in sorted(additions.items())}}, sort_keys=True, indent=2) + '\n').encode()
    aar['classes.jar'] = packed(classes)
    # Preserve every outer AAR entry's metadata/data; only classes.jar changes.
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output, 'w') as final:
        for info in original.infolist(): final.writestr(info, aar[info.filename])
    verify_derived(source, output, namespace)
    print('PREPARED: shared ' + namespace + '.audio.CallRouteMonoMixer added; native code unchanged')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True)
    parser.add_argument('--output')
    parser.add_argument('--inspect', action='store_true', help='Print supported or legacy without modifying files')
    parser.add_argument('--original-sha256', action='store_true', help='Print the retained original upstream AAR hash')
    parser.add_argument('--namespace', required=True, choices=['org.webrtc', 'io.getstream.webrtc'])
    parser.add_argument('--android-jar')
    parser.add_argument('--source-output')
    parser.add_argument('--require-callback', action='store_true')
    parser.add_argument('--verify-upstream', help='Only verify final --input derives from this original AAR')
    args = parser.parse_args()
    if args.original_sha256:
        aar = entries(Path(args.input).read_bytes()); classes = entries(aar['classes.jar'])
        marker_path, _ = resource_paths(args.namespace)
        value = json.loads(classes[marker_path]).get('upstream_aar_sha256') if marker_path in classes else hashlib.sha256(Path(args.input).read_bytes()).hexdigest()
        if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
            raise ValueError('Invalid original upstream AAR hash')
        print(value)
    elif args.inspect:
        aar = entries(Path(args.input).read_bytes())
        print('supported' if callback_available(entries(aar['classes.jar']), args.namespace) else 'legacy')
    elif args.verify_upstream:
        verify_derived(args.verify_upstream, args.input, args.namespace)
    elif args.output:
        prepare(args.input, args.output, args.namespace, args.android_jar, args.require_callback, args.source_output)
    else: parser.error('--output or --verify-upstream is required')

if __name__ == '__main__':
    try: main()
    except (ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        raise SystemExit('Playback processor packaging failed: ' + str(error))
