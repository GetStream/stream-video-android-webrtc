# Stream Video Android WebRTC

This repository builds and publishes WebRTC Android AAR artifacts to the [Stream Maven repository](https://browse.stream-io-repo.com/releases/) for easy consumption in Android applications. 
The [Stream video SDK](https://github.com/GetStream/stream-video-android) also uses the this artifact

The WebRTC source code comes from the [getStream/webrtc](https://github.com/GetStream/webrtc) repository, which is built using the `build-webrtc` workflow and the resulting AAR file is placed in this repository for publishing.

## GitHub Actions Workflow

There are two main workflows in the project - `build-webrtc.yml` and `publish-webrtc.yml`
- The `build-webrtc.yml` workflow provides an option to build from the a given branch of [webrtc](https://github.com/GetStream/webrtc) repo. 

- The `publish-webrtc.yml` workflow handles the publishing part of the artifact

## Artifact Storage

The compiled WebRTC AAR artifacts are stored in the `artifacts/` directory:

```
artifacts/
└── libwebrtc.aar
```

The AAR file must be placed in this directory before publishing can occur.

## Maven Dependency

Add the Stream Maven repository to your `settings.gradle`:

```gradle
dependencyResolutionManagement {
    repositories {
        google()
        mavenCentral()
        maven { url 'https://stream-io-repo.com' }
    }
}
```

Earlier versions remain available from Maven Central.

To use the compiled WebRTC library in your Android application, add the following dependency to your `build.gradle` file:

### For Release Versions

```gradle
dependencies {
    implementation 'io.getstream:stream-video-webrtc-android:137.0.1'
}
```

### For Snapshot Versions (Development)

```gradle
repositories {
    maven { url 'https://snapshots.stream-io-repo.com' }
}

dependencies {
    implementation 'io.getstream:stream-video-webrtc-android:137.0.1-SNAPSHOT'
}
```

### Dependency Details

- **Group ID**: `io.getstream`
- **Artifact ID**: `stream-video-webrtc-android`
- **Repository**: Stream Maven repository (`stream-io-repo.com`, snapshots on `snapshots.stream-io-repo.com`)
- **Latest Version**: Check the [releases page](https://github.com/GetStream/stream-video-android-webrtc/releases) for the current version

### Audio-only build

`io.getstream:stream-video-webrtc-android-audioonly` is WebRTC built without video, with the same `org.webrtc` classes. It declares the `io.getstream:stream-video-webrtc-android` capability, so Gradle fails with a capability conflict when both artifacts are on one classpath. Use one or the other.

`io.getstream:stream-video-webrtc-android-audioonly-repackaged` is the same build with `io.getstream.webrtc` classes. It conflicts the same way with `io.getstream:stream-video-webrtc-android-repackaged`.

Choose a single namespace per application. Even across namespaces the 156.0.12 inputs share 35 classes under `J` and `org.jni_zero`, which can trigger Android duplicate-class errors.

## Shared playback processor (opt-in)

A wrapper built from an AAR containing [WebRTC PR #174](https://github.com/GetStream/webrtc/pull/174)
includes `CallRouteMonoMixer` in its `classes.jar`. Native Android, React Native Android and Flutter
Android hosts can register the same Java implementation once when creating their audio module:

```java
import android.content.Context;
import android.media.AudioManager;
import org.webrtc.audio.CallRouteMonoMixer;
import org.webrtc.audio.JavaAudioDeviceModule;

AudioManager audioManager = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
JavaAudioDeviceModule module = JavaAudioDeviceModule.builder(context)
    .setUseStereoOutput(true)
    .setPlaybackAudioProcessor(new CallRouteMonoMixer(audioManager))
    .createAudioDeviceModule();
```

This example enables stereo playback. If the host already configures output channels, keep its setting.
The mixer leaves mono output unchanged. For either repackaged artifact, change both imports to `io.getstream.webrtc.audio`.
The full and audio-only artifacts use the same source and API; do not combine artifacts with the
same Java namespace. There is no Kotlin runtime or mobile SDK dependency. Framework hosts register
on the builder they actually use; copying the processor into each SDK is unnecessary.

The processor averages interleaved PCM16 left/right samples onto both channels on Bluetooth SCO
routes, and on Samsung speaker/earpiece routes in `MODE_IN_COMMUNICATION`. Other routes keep stereo.
A signal present on only one channel becomes half amplitude in each channel. Route inspection
requires API 23; older platforms pass through. Route/mode updates are observed within ten playback
callbacks (normally 100 ms), immediately on track recreation. This processor does not set audio mode,
select a route, or own/release the track.

One instance belongs to one audio device module/playback thread. The synchronous callback borrows
native-endian PCM16 for `[0, sizeInBytes)` only; it retains neither PCM nor a strong track reference.
It preserves buffer position, limit and byte order, uses absolute accesses and allocates only a weak
identity when the track changes. Invalid/incomplete stereo sizes pass through. WebRTC's callback
runner bypasses processing while muted, restores the write buffer, and silences the current frame
and disables the processor for that playback thread if it throws. Never block, retain buffers or
write to the Android track from a processor.

**Dependency gate:** a released wrapper must contain the matching callback API before applications
can compile this registration. No future version is assumed here. Older upstream AARs remain
byte-for-byte unchanged and do not expose this helper. An incomplete callback API fails preparation
clearly. Use strict mode below when the helper is required.

## Java-only preparation and checks

`tools/prepare_aar.py` is the single preparation path used by Gradle publications and
`publish-from-webrtc.yml`. It compiles the canonical Java source once per namespace with Java 8
bytecode, adds only helper classes/license/provenance to `classes.jar`, and preserves all upstream
classes, resources and native library bytes. No native ABI is compiled. Use JDK 17 or newer to read WebRTC class files
(version 61) and an Android API 23+ `android.jar` to prepare callback-capable input.
Legacy and already matching prepared inputs need neither Android tooling nor compilation.

```sh
# Java fixture tests for all four variants, legacy compatibility and packaged consumer execution.
python3 -m unittest discover -s tests -p 'test_*.py' -v

# Local-only input override: does not change committed artifacts or dependency versions.
./gradlew check prepareAar androidSourcesJar \
  -PwebrtcAar=/path/to/patched-arm64.aar \
  -PandroidJar=/path/to/android.jar -PrequirePlaybackProcessor=true
# Select repackaged, audio-only or audio-only-repackaged with -PpublishVariant=... .
```

The output is `build/prepared-aars/<variant>/<input artifact filename>`. Every direct publication
task consumes this prepared output, including the audio-only Gradle module variants. Sources
companions include the generated source in the matching namespace. Existing coordinates, signing,
POM metadata and audio-only capability conflicts are preserved.

`check` runs the packaging tests and `testMixer`. The latter compiles the canonical
`tests/java/org/webrtc/audio/CallRouteMonoMixerTest.java` against the **prepared AAR**, then runs
19 Robolectric tests, including actual API 22/23 sandboxes. Repackaged tests are generated in the
matching namespace from the same test source. Production mixer source is never compiled into the
test host. Test-only JUnit, Truth, Robolectric, Mockito and Android API dependencies are resolved
only for callback-capable inputs; legacy inputs explicitly skip without resolving them or needing
an Android SDK. These configurations are not publication dependencies or components.

```sh
./gradlew testMixer -PwebrtcAar=/path/to/patched-arm64.aar \
  -PandroidJar=/path/to/android.jar -PrequirePlaybackProcessor=true
```

Inspection (`--inspect`) distinguishes `legacy`, `prepared` (matching helper, no compilation) and
`supported` (callback present, compilation required). Promotions with a matching helper skip SDK
installation. Inspection and copy paths read only `classes.jar`; native entries are streamed during
augmentation/verification. ZIPs are checked before decompression: at most 100,000 entries, 2 GiB
uncompressed overall, 512 MiB per entry, 256 MiB for `classes.jar` and a 1000:1 compression ratio.
Malformed inputs fail clearly. Compilation puts the Android API jar first and disables annotation
processing and implicit source compilation, so bundled platform classes/sources cannot override SDK
symbols. Packaging fixtures are synthetic; physical route behavior still needs phone validation.

## Publishing process

`publish-from-webrtc.yml` prepares downloaded AARs before its existing artifact commit, Maven tasks,
GitHub release assets and SBOM generation. Legacy AARs pass through. For transformed AARs the workflow
retains original upstream bytes separately. Before any artifact commit or publication, a mandatory
gate checks every variant's derivation (including audio-only), authenticates available upstream
SBOMs and verifies their raw-AAR hashes. Missing SBOMs are allowed only for legacy inputs or variants
without an upstream SBOM mapping; a missing expected SBOM for callback-capable full/repackaged input
fails the gate. Attestation authenticates upstream bytes, not the wrapper's added mixer. Packaging
and packaged-mixer tests also run before publication. The later optional SBOM job describes the
final distributed AAR; it is no longer the first verification point.
GitHub releases also carry `upstream-<aar filename>` companions so promotion of an already prepared
release retains upstream verification; these companions are not Maven artifacts. Local feature
changes do not commit AARs or change published dependency versions.

## License

This project is licensed under the BSD 3-Clause License - see the [LICENSE](LICENSE) file for details.
