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

    def test_numeric_android_platform_selection_ignores_too_old_platforms(self):
        sdk=self.work/'sdk'
        for version in ['9','23','35','36']:
            p=sdk/'platforms'/('android-'+version)/'android.jar';p.parent.mkdir(parents=True);p.write_bytes(b'jar')
        with patch.dict(os.environ,{'ANDROID_HOME':str(sdk)},clear=True):
            self.assertEqual(pack.android_jar(None).parent.name,'android-36')

    def test_upstream_source_and_release_bytes_are_distinct_sbom_inputs(self):
        workflow=(ROOT/'.github/workflows/publish-from-webrtc.yml').read_text()
        self.assertLess(workflow.index('- name: Prepare shared playback processor'),workflow.index('- name: Commit AAR artifact'))
        self.assertIn('--upstream-file "upstream-aars/$asset_name"',workflow)
        self.assertIn('--file "artifacts/$asset_name"',workflow)
        self.assertIn('gh attestation verify',workflow)
        self.assertIn('--verify-upstream "upstream-aars/$asset_name"',workflow)

if __name__=='__main__': unittest.main()
