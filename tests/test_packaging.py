"""Packaging tests use Java-only fixtures, never compile/download any native ABI."""
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('prepare_aar', ROOT/'tools/prepare_aar.py')
pack = importlib.util.module_from_spec(spec); spec.loader.exec_module(pack)


class PackagingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(); cls.root = Path(cls.folder.name)
        sources = {
            'android/os/Build.java': 'package android.os; public class Build {public static String MANUFACTURER="samsung"; public static class VERSION {public static int SDK_INT=35;}}',
            'android/media/AudioManager.java': 'package android.media; public class AudioManager {public static final int MODE_IN_COMMUNICATION=3; public int mode=3; public int getMode(){return mode;}}',
            'android/media/AudioDeviceInfo.java': 'package android.media; public class AudioDeviceInfo {public static final int TYPE_BLUETOOTH_SCO=7,TYPE_BUILTIN_SPEAKER=2,TYPE_BUILTIN_EARPIECE=1; public int getType(){return 7;}}',
            'android/media/AudioTrack.java': 'package android.media; public class AudioTrack {public int getChannelCount(){return 2;} public AudioDeviceInfo getRoutedDevice(){return new AudioDeviceInfo();}}',
        }
        cls.android = cls.root/'android.jar'
        cls.compile_jar(sources, cls.android)
        cls.fixtures = {}
        for namespace in ['org.webrtc','io.getstream.webrtc']:
            for api in ['legacy','supported','malformed']:
                callback = '' if api == 'legacy' else 'public interface PlaybackAudioProcessor {void process(android.media.AudioTrack t, java.nio.ByteBuffer b, '+ ('int n' if api == 'supported' else 'long n') + ');}'
                setter = '' if api == 'legacy' else 'public Builder setPlaybackAudioProcessor(PlaybackAudioProcessor p){return this;}'
                java = 'package '+namespace+'.audio; public class JavaAudioDeviceModule {'+callback+' public static class Builder {'+setter+'}}'
                out = cls.root/(namespace+'-'+api+'.jar')
                cls.compile_jar({namespace.replace('.','/')+'/audio/JavaAudioDeviceModule.java':java},out,cls.android)
                cls.fixtures[(namespace,api)] = out.read_bytes()

    @classmethod
    def tearDownClass(cls): cls.folder.cleanup()

    @classmethod
    def compile_jar(cls, files, output, cp=None):
        folder=Path(tempfile.mkdtemp(dir=cls.root)); sources=[]
        for name,text in files.items():
            p=folder/name; p.parent.mkdir(parents=True,exist_ok=True); p.write_text(text); sources.append(str(p))
        classes=folder/'classes'; classes.mkdir()
        args=['javac','--release','8','-Xlint:-options','-d',str(classes)]
        if cp: args += ['-cp',str(cp)]
        subprocess.run(args+sources,check=True,capture_output=True)
        output.write_bytes(pack.packed({p.relative_to(classes).as_posix():p.read_bytes() for p in classes.rglob('*.class')}))

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.work=Path(self.temp.name)
    def tearDown(self): self.temp.cleanup()

    def aar(self, namespace='org.webrtc', api='supported', extra=None):
        data={'classes.jar':self.fixtures[(namespace,api)],'AndroidManifest.xml':b'manifest',
              'jni/arm64-v8a/libfixture.so':b'opaque native fixture; not a compiled library','assets/keep':b'unchanged'}
        if extra: data.update(extra)
        path=self.work/'input.aar'; path.write_bytes(pack.packed(data)); return path

    def test_all_four_variants_have_namespace_correct_mixer_and_preserve_native(self):
        for variant,namespace in [('default','org.webrtc'),('audio-only','org.webrtc'),('repackaged','io.getstream.webrtc'),('audio-only-repackaged','io.getstream.webrtc')]:
            with self.subTest(variant=variant):
                source=self.aar(namespace); final=self.work/(variant+'.aar'); generated=self.work/(variant+'-sources')
                self.assertTrue(pack.prepare(source,final,namespace,self.android,True,generated))
                pack.verify_derived(source,final,namespace)
                content=pack.entries(final.read_bytes()); classes=pack.entries(content['classes.jar'])
                prefix=namespace.replace('.','/')+'/audio/CallRouteMonoMixer'
                self.assertIn(prefix+'.class',classes); self.assertIn(prefix+'$Api23.class',classes)
                marker, license_path = pack.resource_paths(namespace)
                self.assertIn(marker, classes.keys())
                self.assertIn(license_path, classes.keys())
                other = 'io.getstream.webrtc' if namespace == 'org.webrtc' else 'org.webrtc'
                self.assertTrue(set(pack.resource_paths(other)).isdisjoint(classes))
                self.assertEqual(content['jni/arm64-v8a/libfixture.so'],pack.entries(source.read_bytes())['jni/arm64-v8a/libfixture.so'])
                self.assertTrue((generated/(prefix+'.java')).is_file())
                jar=self.work/(variant+'.jar'); jar.write_bytes(content['classes.jar'])
                java='package example; import '+namespace+'.audio.*; public class Consumer {public static void main(String[] a){ java.nio.ByteBuffer b=java.nio.ByteBuffer.allocate(4).order(java.nio.ByteOrder.nativeOrder()); b.putShort(0,(short)0);b.putShort(2,(short)1000); new CallRouteMonoMixer(new android.media.AudioManager()).process(new android.media.AudioTrack(),b,4);if(b.getShort(0)!=500||b.getShort(2)!=500)throw new AssertionError();new JavaAudioDeviceModule.Builder().setPlaybackAudioProcessor(new CallRouteMonoMixer(new android.media.AudioManager()));}}'
                consumer=self.work/(variant+'-consumer.jar'); self.compile_jar({'example/Consumer.java':java},consumer,os.pathsep.join(map(str,[jar,self.android])))
                subprocess.run(['java','-cp',os.pathsep.join(map(str,[consumer,jar,self.android])),'example.Consumer'],check=True,capture_output=True)

    def test_all_four_legacy_variants_are_byte_for_byte_without_sdk_or_compiler(self):
        for namespace in ['org.webrtc','io.getstream.webrtc']:
            for _ in range(2):
                source=self.aar(namespace,'legacy'); final=self.work/'legacy.aar'
                with patch.object(pack.subprocess,'run',side_effect=AssertionError('compiler used')):
                    self.assertFalse(pack.prepare(source,final,namespace,'missing-android.jar'))
                self.assertEqual(source.read_bytes(),final.read_bytes())

    def test_legacy_input_with_existing_unmarked_mixer_remains_unchanged(self):
        source = self.aar(api='legacy'); files = pack.entries(source.read_bytes())
        classes = pack.entries(files['classes.jar'])
        classes['org/webrtc/audio/CallRouteMonoMixer.class'] = b'pre-callback upstream class'
        files['classes.jar'] = pack.packed(classes); source.write_bytes(pack.packed(files))
        final = self.work/'legacy-copy.aar'
        self.assertEqual(pack.inspect_input(source, 'org.webrtc'), 'legacy')
        self.assertEqual(pack.original_sha256(source, 'org.webrtc'), pack.file_sha256(source))
        self.assertFalse(pack.prepare(source, final, 'org.webrtc'))
        self.assertEqual(source.read_bytes(), final.read_bytes())
        pack.verify_derived(source, final, 'org.webrtc')

    def test_require_callback_fails_clearly_on_legacy(self):
        with self.assertRaisesRegex(ValueError,'Playback processor API missing'):
            pack.prepare(self.aar(api='legacy'),self.work/'out.aar','org.webrtc',require=True)

    def test_malformed_callback_fails_instead_of_silent_legacy_fallback(self):
        with self.assertRaisesRegex(ValueError,'Incomplete playback processor API'):
            pack.prepare(self.aar(api='malformed'),self.work/'out.aar','org.webrtc',self.android)

    def test_wrong_namespace_fails(self):
        with self.assertRaisesRegex(ValueError,'Missing JavaAudioDeviceModule'):
            pack.prepare(self.aar(),self.work/'out.aar','io.getstream.webrtc',self.android)

    def test_prepared_input_is_idempotent_without_compiler_and_can_verify_raw_upstream(self):
        source=self.aar(); one=self.work/'one.aar'; two=self.work/'two.aar'
        pack.prepare(source,one,'org.webrtc',self.android)
        with patch.object(pack.subprocess,'run',side_effect=AssertionError('compiler used')):
            pack.prepare(one,two,'org.webrtc','missing.jar',True)
        self.assertEqual(one.read_bytes(),two.read_bytes()); pack.verify_derived(source,two,'org.webrtc')

    def test_original_hash_cli_retains_raw_provenance_in_both_namespaces(self):
        import hashlib
        for namespace in ['org.webrtc', 'io.getstream.webrtc']:
            source = self.aar(namespace); final = self.work/'prepared.aar'
            expected = hashlib.sha256(source.read_bytes()).hexdigest()
            pack.prepare(source, final, namespace, self.android)
            actual = subprocess.check_output(['python3', str(ROOT/'tools/prepare_aar.py'),
                '--input', str(final), '--namespace', namespace, '--original-sha256'], text=True).strip()
            self.assertEqual(expected, actual)

    def test_changed_original_java_or_native_fails_derivation_check(self):
        source=self.aar(); final=self.work/'out.aar';pack.prepare(source,final,'org.webrtc',self.android)
        files=pack.entries(final.read_bytes());files['jni/arm64-v8a/libfixture.so']=b'wrong';final.write_bytes(pack.packed(files))
        with self.assertRaisesRegex(ValueError,'changed upstream AAR entry'): pack.verify_derived(source,final,'org.webrtc')

    def test_changed_upstream_java_class_fails_derivation_check(self):
        source = self.aar(); final = self.work/'out.aar'
        pack.prepare(source, final, 'org.webrtc', self.android)
        files = pack.entries(final.read_bytes()); classes = pack.entries(files['classes.jar'])
        classes['org/webrtc/audio/JavaAudioDeviceModule$Builder.class'] = b'changed upstream class'
        files['classes.jar'] = pack.packed(classes); final.write_bytes(pack.packed(files))
        with self.assertRaisesRegex(ValueError, 'changed upstream Java classes/resources'):
            pack.verify_derived(source, final, 'org.webrtc')

    def test_inspection_and_copy_paths_do_not_read_native_payloads_or_rehash_prepared_input(self):
        source = self.aar(api='legacy'); final = self.work/'legacy.aar'
        read = zipfile.ZipFile.read
        def without_native(archive, name, *args, **kwargs):
            entry = name.filename if isinstance(name, zipfile.ZipInfo) else name
            self.assertFalse(entry.startswith('jni/'), 'Native payload decompressed on inspection/copy path')
            return read(archive, name, *args, **kwargs)
        with patch.object(zipfile.ZipFile, 'read', without_native):
            self.assertEqual(pack.inspect_input(source, 'org.webrtc'), 'legacy')
            pack.original_sha256(source, 'org.webrtc')
            pack.prepare(source, final, 'org.webrtc')
        source = self.aar(); prepared = self.work/'prepared.aar'
        pack.prepare(source, prepared, 'org.webrtc', self.android)
        with patch.object(zipfile.ZipFile, 'read', without_native), patch.object(pack, 'file_sha256', side_effect=AssertionError('Prepared input rehashed')):
            self.assertEqual(pack.inspect_input(source, 'org.webrtc'), 'supported')
            self.assertEqual(pack.inspect_input(prepared, 'org.webrtc'), 'prepared')
            pack.original_sha256(prepared, 'org.webrtc')
            pack.prepare(prepared, self.work/'again.aar', 'org.webrtc', 'missing.jar')

    def test_archive_metadata_limits_fail_before_decompression(self):
        blob = pack.packed({'one': b'x' * 50, 'two': b'y' * 50})
        for key, value, message in [('MAX_ENTRIES', 1, 'entry count'),
                ('MAX_ENTRY_BYTES', 10, 'entry size'), ('MAX_COMPRESSION_RATIO', 1, 'compression ratio')]:
            with self.subTest(limit=key), patch.object(pack, key, value), patch.object(zipfile.ZipFile, 'read', side_effect=AssertionError('Read before checking bounds')):
                with self.assertRaisesRegex(ValueError, message): pack.entries(blob)
        with patch.object(pack, 'MAX_CLASSES_BYTES', 10), self.assertRaisesRegex(ValueError, 'uncompressed size'):
            pack.entries(blob)

    def test_missing_classes_and_truncated_class_have_friendly_cli_errors(self):
        missing = self.work/'missing.aar'; missing.write_bytes(pack.packed({'manifest': b'none'}))
        for args in [['--inspect'], ['--original-sha256'], ['--verify-upstream', str(missing)], ['--output', str(self.work/'out.aar')]]:
            result = subprocess.run(['python3', str(ROOT/'tools/prepare_aar.py'), '--input', str(missing), '--namespace', 'org.webrtc', *args], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0); self.assertIn('Input AAR has no classes.jar', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
        source = self.aar(); files = pack.entries(source.read_bytes()); classes = pack.entries(files['classes.jar'])
        classes['org/webrtc/audio/JavaAudioDeviceModule$Builder.class'] = b'\xca\xfe\xba\xbe'
        files['classes.jar'] = pack.packed(classes); source.write_bytes(pack.packed(files))
        result = subprocess.run(['python3', str(ROOT/'tools/prepare_aar.py'), '--input', str(source), '--namespace', 'org.webrtc', '--inspect'], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0); self.assertIn('Playback processor packaging failed:', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_android_sdk_symbols_win_over_input_platform_classes_and_sources(self):
        source = self.aar(); poison = self.work/'poison.jar'
        self.compile_jar({'android/media/AudioTrack.java': 'package android.media; public class AudioTrack {}'}, poison)
        files = pack.entries(source.read_bytes()); classes = pack.entries(files['classes.jar'])
        classes.update(pack.entries(poison.read_bytes()))
        classes['android/media/AudioTrack.java'] = b'not valid source and must never be implicitly compiled'
        files['classes.jar'] = pack.packed(classes); source.write_bytes(pack.packed(files))
        self.assertTrue(pack.prepare(source, self.work/'out.aar', 'org.webrtc', self.android))
        pack.verify_derived(source, self.work/'out.aar', 'org.webrtc')
        consumer = self.work/'PlatformSymbols.java'
        consumer.write_text('class PlatformSymbols { int channels(android.media.AudioTrack track) { return track.getChannelCount(); } }')
        old_order = subprocess.run(['javac', '--release', '8', '-classpath',
            os.pathsep.join(map(str, [poison, self.android])), '-d', str(self.work/'old-order'), str(consumer)],
            capture_output=True, text=True)
        self.assertNotEqual(old_order.returncode, 0)
        self.assertIn('getChannelCount', old_order.stderr)

    def test_unmarked_mixer_collision_fails(self):
        source=self.aar();files=pack.entries(source.read_bytes());classes=pack.entries(files['classes.jar'])
        classes['org/webrtc/audio/CallRouteMonoMixer.class']=b'not ours';files['classes.jar']=pack.packed(classes);source.write_bytes(pack.packed(files))
        with self.assertRaisesRegex(ValueError,'unmarked CallRouteMonoMixer'):
            pack.prepare(source,self.work/'out.aar','org.webrtc',self.android)

    def test_signed_input_is_not_silently_invalidated(self):
        source=self.aar();files=pack.entries(source.read_bytes());classes=pack.entries(files['classes.jar'])
        classes['META-INF/THIRD-PARTY.SF']=b'signature';files['classes.jar']=pack.packed(classes);source.write_bytes(pack.packed(files))
        with self.assertRaisesRegex(ValueError,'signed classes.jar'):
            pack.prepare(source,self.work/'out.aar','org.webrtc',self.android)

    def test_signed_outer_callback_aar_is_not_silently_invalidated(self):
        for namespace in ['org.webrtc', 'io.getstream.webrtc']:
            with self.subTest(namespace=namespace):
                source = self.aar(namespace, extra={'META-INF/SIGNER.SF': b'signature marker',
                    'META-INF/SIGNER.RSA': b'signature block marker'})
                with self.assertRaisesRegex(ValueError, 'signed AAR'):
                    pack.prepare(source, self.work/'signed-out.aar', namespace, self.android)

    def test_outer_signature_markers_on_unchanged_inputs_remain_byte_identical(self):
        for namespace in ['org.webrtc', 'io.getstream.webrtc']:
            source = self.aar(namespace, 'legacy', extra={'META-INF/SIGNER.SF': b'signature marker'})
            final = self.work/'legacy-signed-copy.aar'
            self.assertFalse(pack.prepare(source, final, namespace))
            self.assertEqual(source.read_bytes(), final.read_bytes())
            raw = self.aar(namespace); prepared = self.work/'prepared-for-signing.aar'
            pack.prepare(raw, prepared, namespace, self.android)
            files = pack.entries(prepared.read_bytes()); files['META-INF/SIGNER.SF'] = b'signature marker'
            prepared.write_bytes(pack.packed(files))
            with patch.object(pack.subprocess, 'run', side_effect=AssertionError('Recompiled unchanged signed input')):
                pack.prepare(prepared, final, namespace, 'missing.jar')
            self.assertEqual(prepared.read_bytes(), final.read_bytes())

    def assert_malformed_aar_cli_errors(self, source, message=None):
        commands = [
            ('prepare_aar.py', ['--inspect'], 'Playback processor packaging failed:'),
            ('verify_upstream.py', ['--upstream', str(source)], 'Upstream verification failed:'),
        ]
        for tool, extra, prefix in commands:
            with self.subTest(tool=tool, source=source.name):
                result = subprocess.run(['python3', str(ROOT/'tools'/tool), '--input', str(source),
                    '--namespace', 'org.webrtc', *extra], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(prefix, result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                if message:
                    self.assertIn(message, result.stderr)

    def test_encrypted_and_unsupported_zip_metadata_fail_clearly(self):
        import struct
        clean = pack.packed({'classes.jar': self.fixtures[('org.webrtc', 'supported')]})
        for kind in ['encrypted', 'unsupported']:
            blob = bytearray(clean); central = blob.index(b'PK\x01\x02')
            if kind == 'encrypted':
                struct.pack_into('<H', blob, 6, 1)
                struct.pack_into('<H', blob, central + 8, 1)
            else:
                struct.pack_into('<H', blob, 8, 99)
                struct.pack_into('<H', blob, central + 10, 99)
            source = self.work/(kind+'.aar'); source.write_bytes(blob)
            message = ('Encrypted ZIP entries are not supported' if kind == 'encrypted'
                else 'Unsupported ZIP compression method: 99')
            with patch.object(zipfile.ZipFile, 'read', side_effect=AssertionError('Read before metadata rejection')):
                with self.assertRaisesRegex(ValueError, message):
                    with pack.open_aar(source):
                        self.fail('Accepted unsupported ZIP metadata')
            self.assert_malformed_aar_cli_errors(source, message)

    @unittest.skipIf(pack.lzma is None, 'Optional LZMA codec unavailable')
    def test_corrupt_lzma_member_fails_clearly(self):
        import struct
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_LZMA) as archive:
            archive.writestr('classes.jar', self.fixtures[('org.webrtc', 'supported')])
        blob = bytearray(stream.getvalue())
        name_size, extra_size = struct.unpack_from('<HH', blob, 26)
        offset = 30 + name_size + extra_size
        blob[offset + 4] = 255  # Invalid LZMA filter properties, before compressed data.
        source = self.work/'corrupt-lzma.aar'; source.write_bytes(blob)
        with zipfile.ZipFile(source) as archive:
            with self.assertRaises(pack.lzma.LZMAError):
                archive.read('classes.jar')
        self.assert_malformed_aar_cli_errors(source)

    def test_corrupt_deflate_and_truncated_archives_fail_clearly(self):
        import struct
        clean = pack.packed({'classes.jar': self.fixtures[('org.webrtc', 'supported')]})
        blob = bytearray(clean)
        name_size, extra_size = struct.unpack_from('<HH', blob, 26)
        offset = 30 + name_size + extra_size
        blob[offset] = (blob[offset] & ~6) | 6  # Reserved DEFLATE block type.
        corrupt = self.work/'corrupt.aar'; corrupt.write_bytes(blob)
        truncated = self.work/'truncated.aar'; truncated.write_bytes(clean[:-30])
        for source in [corrupt, truncated]:
            self.assert_malformed_aar_cli_errors(source)

    def test_zip_reader_exception_variants_are_reported_by_both_clis(self):
        import runpy
        import sys
        import zlib
        source = self.aar()
        error_types = [zlib.error, RuntimeError, NotImplementedError, EOFError]
        if pack.lzma is not None:
            error_types.append(pack.lzma.LZMAError)
        for error_type in error_types:
            for tool, extra, prefix in [('prepare_aar.py', ['--inspect'], 'Playback processor packaging failed:'),
                    ('verify_upstream.py', ['--upstream', str(source)], 'Upstream verification failed:')]:
                with self.subTest(error=error_type.__name__, tool=tool):
                    args = [str(ROOT/'tools'/tool), '--input', str(source), '--namespace', 'org.webrtc', *extra]
                    with patch.object(sys, 'argv', args), patch.dict(sys.modules, {'prepare_aar': pack}), \
                            patch.object(zipfile.ZipFile, 'read', side_effect=error_type('Malformed ZIP member')):
                        with self.assertRaises(SystemExit) as failure:
                            runpy.run_path(str(ROOT/'tools'/tool), run_name='__main__')
                    self.assertIn(prefix, str(failure.exception))

    def test_legacy_inputs_work_without_optional_lzma_module(self):
        script = '''import builtins, runpy, sys
original_import = builtins.__import__
def without_lzma(name, *args, **kwargs):
    if name in ('lzma', '_lzma'):
        raise ImportError('Optional LZMA codec unavailable')
    return original_import(name, *args, **kwargs)
builtins.__import__ = without_lzma
sys.path.insert(0, sys.argv[1])
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''
        source = self.aar(api='legacy')
        for tool, extra in [('prepare_aar.py', ['--inspect']),
                ('verify_upstream.py', ['--upstream', str(source)])]:
            with self.subTest(tool=tool):
                result = subprocess.run(['python3', '-c', script, str(ROOT/'tools'),
                    str(ROOT/'tools'/tool), '--input', str(source), '--namespace', 'org.webrtc', *extra],
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_malformed_sbom_shapes_report_verification_errors(self):
        source = self.aar(api='legacy'); sbom = self.work/'malformed-sbom.json'
        invalid_components = [None, [], 'component', 42]
        malformed = [None, [], 'document', {'metadata': None}, {'metadata': []}]
        malformed += [{'metadata': {'component': value}} for value in invalid_components]
        malformed += [{'metadata': {'component': {'hashes': value}}}
            for value in [None, {}, 'hashes', [None], [[]], ['hash'], [{'alg': []}],
                [{'alg': 'SHA-256', 'content': None}]]]
        for document in malformed:
            with self.subTest(document=document):
                sbom.write_text(json.dumps(document))
                result = subprocess.run(['python3', str(ROOT/'tools/verify_upstream.py'),
                    '--input', str(source), '--upstream', str(source), '--namespace', 'org.webrtc',
                    '--sbom', str(sbom)], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Upstream verification failed:', result.stderr)
                self.assertNotIn('Traceback', result.stderr)

    def test_numeric_android_platform_selection_ignores_too_old_platforms(self):
        sdk=self.work/'sdk'
        for version in ['9','23','35','36']:
            p=sdk/'platforms'/('android-'+version)/'android.jar';p.parent.mkdir(parents=True);p.write_bytes(b'jar')
        with patch.dict(os.environ,{'ANDROID_HOME':str(sdk)},clear=True):
            self.assertEqual(pack.android_jar(None).parent.name,'android-36')

    def test_only_old_android_platforms_are_rejected(self):
        sdk = self.work/'old-sdk'
        for version in ['9', '22']:
            jar = sdk/'platforms'/('android-'+version)/'android.jar'
            jar.parent.mkdir(parents=True); jar.write_bytes(b'jar')
        with patch.dict(os.environ, {'ANDROID_HOME': str(sdk)}, clear=True):
            with self.assertRaisesRegex(ValueError, 'Android API 23'):
                pack.android_jar(None)

    def test_prepublication_verification_checks_raw_hash_and_all_variant_derivations(self):
        import hashlib
        verifier_spec = importlib.util.spec_from_file_location('verify_upstream', ROOT/'tools/verify_upstream.py')
        import sys
        with patch.dict(sys.modules, {'prepare_aar': pack}):
            verifier = importlib.util.module_from_spec(verifier_spec); verifier_spec.loader.exec_module(verifier)
        for namespace in ['org.webrtc', 'io.getstream.webrtc']:
            raw = self.aar(namespace); final = self.work/'checked.aar'
            pack.prepare(raw, final, namespace, self.android)
            sbom = self.work/'upstream.json'
            sbom.write_text(json.dumps({'metadata': {'component': {'hashes': [
                {'alg': 'SHA-256', 'content': hashlib.sha256(raw.read_bytes()).hexdigest()}]}}}))
            verifier.verify(raw, final, namespace, sbom)
            verifier.verify(raw, final, namespace)  # Audio-only has no upstream SBOM.
            sbom.write_text(json.dumps({'metadata': {'component': {'hashes': []}}}))
            with self.assertRaisesRegex(ValueError, 'Upstream SBOM SHA-256 mismatch'):
                verifier.verify(raw, final, namespace, sbom)
        workflow = (ROOT/'.github/workflows/publish-from-webrtc.yml').read_text()
        gate = workflow[workflow.index('- name: Verify upstream provenance before publication'):workflow.index('- name: Commit AAR artifact')]
        self.assertNotIn('select(.upstream_sbom', gate)
        self.assertIn('.variant, .asset_name, .upstream_sbom', gate)
        self.assertIn('gh attestation verify', gate)
        self.assertIn('tools/verify_upstream.py', gate)
        self.assertLess(workflow.index('- name: Verify upstream provenance before publication'), workflow.index('- name: Publish\n'))
        self.assertIn('./gradlew testMixer', gate)

    def test_prepublication_shell_gate_fails_before_publish_on_bad_provenance(self):
        import hashlib
        import textwrap
        workflow = (ROOT/'.github/workflows/publish-from-webrtc.yml').read_text()
        gate = workflow.split('- name: Verify upstream provenance before publication', 1)[1].split('- name: Test wrapper packaging', 1)[0]
        script = textwrap.dedent(gate.split('run: |\n', 1)[1])
        workspace = self.work/'gate'; workspace.mkdir()
        (workspace/'tools').symlink_to(ROOT/'tools', target_is_directory=True)
        (workspace/'artifacts').mkdir(); (workspace/'build/upstream-aars').mkdir(parents=True)
        sboms = workspace/'mock-sboms'; sboms.mkdir()
        metadata = []
        for variant, namespace in [('default', 'org.webrtc'), ('repackaged', 'io.getstream.webrtc'),
                ('audio-only', 'org.webrtc'), ('audio-only-repackaged', 'io.getstream.webrtc')]:
            name = variant+'.aar'; raw = workspace/'build/upstream-aars'/name
            shutil.copyfile(self.aar(namespace), raw)
            pack.prepare(raw, workspace/'artifacts'/name, namespace, self.android)
            sbom = variant+'.json' if not variant.startswith('audio-only') else ''
            if sbom:
                (sboms/sbom).write_text(json.dumps({'metadata': {'component': {'hashes': [
                    {'alg': 'SHA-256', 'content': hashlib.sha256(raw.read_bytes()).hexdigest()}]}}}))
            metadata.append({'variant': variant, 'asset_name': name, 'upstream_sbom': sbom})
        binaries = workspace/'bin'; binaries.mkdir()
        gh = binaries/'gh'
        gh.write_text('#!/usr/bin/env python3\n' + textwrap.dedent("""
            import os, sys, shutil
            from pathlib import Path
            args = sys.argv[1:]
            if args[:2] == ['release', 'view']:
                print(os.environ['MOCK_ASSETS'])
            elif args[:2] == ['release', 'download']:
                name = args[args.index('--pattern')+1]
                shutil.copyfile(Path(os.environ['MOCK_SBOMS'])/name, Path(args[args.index('--dir')+1])/name)
            elif args[:2] == ['attestation', 'verify']:
                if os.environ.get('FAIL_ATTESTATION') == '1':
                    sys.exit('attestation rejected')
            else:
                sys.exit('Unexpected gh operation')
        """)); gh.chmod(0o755)
        publications = workspace/'publications.tsv'
        publications.write_text(''.join(x['variant']+'\t'+x['asset_name']+'\tunused\tunused\n' for x in metadata))
        env = dict(os.environ, PUBLICATIONS=str(publications), PATH=str(binaries)+os.pathsep+os.environ['PATH'],
            PUBLICATION_METADATA=json.dumps(metadata), UPSTREAM_TAG='test-tag',
            MOCK_ASSETS='default.json\nrepackaged.json', MOCK_SBOMS=str(sboms))
        def run(**extra):
            return subprocess.run(['bash', '-c', script], cwd=workspace, env=dict(env, **extra), capture_output=True, text=True)
        result = run(); self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count('Verified upstream bytes and wrapper derivation'), 4)
        for malformed in ['[]', '{', json.dumps(metadata[:-1])]:
            result = run(PUBLICATION_METADATA=malformed)
            self.assertNotEqual(result.returncode, 0)
        result = run(FAIL_ATTESTATION='1')
        self.assertNotEqual(result.returncode, 0); self.assertIn('attestation rejected', result.stderr)
        sbom_path = sboms/'default.json'; saved_sbom = sbom_path.read_bytes()
        sbom_path.write_text('{"metadata":{"component":{"hashes":[]}}}')
        result = run(); self.assertNotEqual(result.returncode, 0); self.assertIn('SBOM SHA-256 mismatch', result.stderr)
        sbom_path.write_bytes(saved_sbom)
        audio = workspace/'artifacts/audio-only.aar'; saved_audio = audio.read_bytes()
        files = pack.entries(saved_audio); files['jni/arm64-v8a/libfixture.so'] = b'tampered'
        audio.write_bytes(pack.packed(files))
        result = run(); self.assertNotEqual(result.returncode, 0); self.assertIn('changed upstream AAR entry', result.stderr)
        audio.write_bytes(saved_audio)
        result = run(MOCK_ASSETS='repackaged.json')
        self.assertNotEqual(result.returncode, 0); self.assertIn('Missing required upstream SBOM', result.stdout)
        # A genuinely old full release with no SBOM still passes byte derivation.
        shutil.copyfile(self.aar(api='legacy'), workspace/'build/upstream-aars/default.aar')
        shutil.copyfile(workspace/'build/upstream-aars/default.aar', workspace/'artifacts/default.aar')
        result = run(MOCK_ASSETS='repackaged.json')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('no upstream SBOM available (legacy/audio-only)', result.stdout)

    def test_upstream_source_and_release_bytes_are_distinct_sbom_inputs(self):
        workflow=(ROOT/'.github/workflows/publish-from-webrtc.yml').read_text()
        self.assertLess(workflow.index('- name: Prepare shared playback processor'),workflow.index('- name: Commit AAR artifact'))
        self.assertIn('--upstream-file "upstream-aars/$asset_name"',workflow)
        self.assertIn('--file "artifacts/$asset_name"',workflow)
        self.assertIn('gh attestation verify',workflow)
        self.assertIn('--verify-upstream "upstream-aars/$asset_name"',workflow)

if __name__=='__main__': unittest.main()
