import javax.inject.Inject

plugins {
    base
    id("com.vanniktech.maven.publish") version "0.34.0"
    id("signing")
}

repositories {
    gradlePluginPortal()
    google()
    mavenCentral()
}

val publishVariant = (project.findProperty("publishVariant") ?: "default").toString()

// Each variant publishes one AAR from artifacts/ under its own artifact ID.
private val variantAars = mapOf(
    "default" to "libwebrtc.aar",
    "repackaged" to "libwebrtc-repackaged.aar",
    "audio-only" to "libwebrtc-audio-only.aar",
    "audio-only-repackaged" to "libwebrtc-repackaged-audio-only.aar",
)
require(publishVariant in variantAars) {
    "publishVariant must be one of ${variantAars.keys.joinToString()}"
}
val isRepackaged = publishVariant == "repackaged"
val isAudioOnly = publishVariant == "audio-only"
val isAudioOnlyRepackaged = publishVariant == "audio-only-repackaged"
val mavenArtifactId = when (publishVariant) {
    "repackaged" -> "stream-video-webrtc-android-repackaged"
    "audio-only" -> "stream-video-webrtc-android-audioonly"
    "audio-only-repackaged" -> "stream-video-webrtc-android-audioonly-repackaged"
    else -> "stream-video-webrtc-android"
}
val aarFileName = variantAars.getValue(publishVariant)
val inputAar = providers.gradleProperty("webrtcAar")
    .map { file(it) }.getOrElse(file("artifacts/$aarFileName"))
val aarFile = layout.buildDirectory.file("prepared-aars/$publishVariant/$aarFileName").get().asFile
val processorSources = layout.buildDirectory.dir("generated/processor-sources/$publishVariant")
val processorNamespace = if (isRepackaged || isAudioOnlyRepackaged) "io.getstream.webrtc" else "org.webrtc"
val requireProcessor = providers.gradleProperty("requirePlaybackProcessor").getOrElse("false").toBoolean()
val androidApiJar = providers.gradleProperty("androidJar").orNull
val prepareAar = tasks.register<Exec>("prepareAar") {
    description = "Adds the shared Java processor when the input AAR supports the playback callback."
    inputs.file(inputAar)
    inputs.file("tools/prepare_aar.py")
    inputs.file("processor/src/main/java/org/webrtc/audio/CallRouteMonoMixer.java")
    inputs.file("LICENSE")
    inputs.property("namespace", processorNamespace)
    inputs.property("requirePlaybackProcessor", requireProcessor)
    // Resolve Android only inside the Python tool after capability detection. Legacy inputs
    // remain usable without an Android SDK. Record the configured toolchain for task caching.
    inputs.property("androidJar", androidApiJar ?: "")
    if (androidApiJar != null) inputs.file(androidApiJar)
    val configuredSdk = System.getenv("ANDROID_HOME") ?: System.getenv("ANDROID_SDK_ROOT")
    if (configuredSdk != null) {
        inputs.files(fileTree("$configuredSdk/platforms") { include("android-*/android.jar") })
    }
    val compilerPath = System.getenv("PATH").orEmpty().split(File.pathSeparator)
        .map { file("$it/javac") }.firstOrNull { it.isFile && it.canExecute() }
    if (compilerPath != null) inputs.file(compilerPath.canonicalFile)
    inputs.property("PATH", System.getenv("PATH") ?: "")
    inputs.property("javaRuntime", System.getProperty("java.runtime.version"))
    inputs.property("JAVA_HOME", System.getenv("JAVA_HOME") ?: "")
    inputs.property("ANDROID_HOME", System.getenv("ANDROID_HOME") ?: "")
    inputs.property("ANDROID_SDK_ROOT", System.getenv("ANDROID_SDK_ROOT") ?: "")
    outputs.file(aarFile)
    outputs.dir(processorSources)
    doFirst {
        val arguments = mutableListOf("python3", "tools/prepare_aar.py", "--input", inputAar.absolutePath,
            "--output", aarFile.absolutePath, "--namespace", processorNamespace,
            "--source-output", processorSources.get().asFile.absolutePath)
        if (androidApiJar != null) arguments.addAll(listOf("--android-jar", androidApiJar))
        if (requireProcessor) arguments.add("--require-callback")
        commandLine(arguments)
    }
}

tasks.register<Exec>("testPackaging") {
    description = "Tests Java-only AAR preparation, all namespaces/variants, and legacy compatibility."
    commandLine("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v")
}
apply(from = "tests/mixer-tests.gradle")
tasks.named("check") { dependsOn("testPackaging", "testMixer") }
tasks.named("assemble") { dependsOn(prepareAar) }

tasks.register("verifyAar") {
    dependsOn(prepareAar)
    doLast {
        if (!aarFile.exists()) {
            throw GradleException("$aarFileName not found in artifacts/ directory.")
        }
        println("✅ AAR file verified: ${aarFile.absolutePath}")
        println("   Size: ${aarFile.length()} bytes")
    }
}

val androidSourcesJar = tasks.register<Jar>("androidSourcesJar") {
    destinationDirectory.set(layout.buildDirectory.dir("distributions"))
    archiveBaseName.set(mavenArtifactId)
    archiveClassifier.set("sources")
    dependsOn(prepareAar)
    // Retain the selected AAR companion and include the exact generated Java namespace source.
    from(aarFile)
    from(processorSources)
    includeEmptyDirs = false
}

private fun Provider<Jar>.archivePath() = flatMap(Jar::getArchiveFile).get().asFile.absolutePath

val javadocJar = tasks.register<Jar>("javadocJar") {
    destinationDirectory.set(layout.buildDirectory.dir("distributions"))
    archiveBaseName.set(mavenArtifactId)
    archiveClassifier.set("javadoc")
}

private val isSnapshot = project.findProperty("SNAPSHOT")?.toString()?.toBoolean() == true

// Where to publish: "streamRepo", "central", or both, comma-separated. CI always passes it;
// with nothing passed this stays on Central so a local publishToMavenLocal behaves as before.
// streamRepo stages a Maven-2 tree under build/staged-repo for a separate upload job.
private val publishTargets = providers.gradleProperty("streamPublishTargets")
    .getOrElse("central")
    .split(",")
    .map(String::trim)
    .filter(String::isNotEmpty)
    .toSet()

require(publishTargets.isNotEmpty() && (publishTargets - setOf("central", "streamRepo")).isEmpty()) {
    "'streamPublishTargets' must be a comma-separated subset of central, streamRepo but was '$publishTargets'"
}

if (isSnapshot) {
    version = "${project.version}-SNAPSHOT"
}

// An audio-only AAR has the same classes as the full build in its package, so the two must
// never be on one classpath: audio-only (org.webrtc) with stream-video-webrtc-android, and
// audio-only-repackaged (io.getstream.webrtc) with stream-video-webrtc-android-repackaged.
// Each audio-only module also declares the capability of its full build, so Gradle fails with a
// capability conflict instead of a duplicate-class error at build time. Every version of the
// full build has that capability (it is a module's own coordinates), so this also holds for
// versions published without Gradle module metadata. Builds in different packages can share a
// classpath. Only the audio-only variants publish a .module file.
abstract class ComponentFactory @Inject constructor(val factory: SoftwareComponentFactory)

private val conflictingArtifactId = when {
    isAudioOnly -> "stream-video-webrtc-android"
    isAudioOnlyRepackaged -> "stream-video-webrtc-android-repackaged"
    else -> null
}

val prebuiltAarComponent = if (conflictingArtifactId != null) {
    val component = objects.newInstance<ComponentFactory>().factory.adhoc("prebuiltAar")
    fun prebuiltAarElements(name: String, usage: String) = configurations.create(name) {
        isCanBeConsumed = true
        isCanBeResolved = false
        attributes {
            attribute(Usage.USAGE_ATTRIBUTE, objects.named(usage))
            attribute(Category.CATEGORY_ATTRIBUTE, objects.named(Category.LIBRARY))
            attribute(Bundling.BUNDLING_ATTRIBUTE, objects.named(Bundling.EXTERNAL))
            attribute(LibraryElements.LIBRARY_ELEMENTS_ATTRIBUTE, objects.named("aar"))
        }
        outgoing {
            artifact(aarFile) {
                builtBy(prepareAar)
                type = "aar"
                extension = "aar"
            }
            capability("io.getstream:$mavenArtifactId:${project.version}")
            capability("io.getstream:$conflictingArtifactId:${project.version}")
        }
    }
    component.addVariantsFromConfiguration(prebuiltAarElements("apiElements", Usage.JAVA_API)) {
        mapToMavenScope("compile")
    }
    component.addVariantsFromConfiguration(prebuiltAarElements("runtimeElements", Usage.JAVA_RUNTIME)) {
        mapToMavenScope("runtime")
    }
    component
} else {
    null
}

tasks.register("printAllArtifacts") {
    dependsOn(prepareAar, androidSourcesJar, javadocJar)

    doLast {
    println("📦 Artifacts that will be published:")
    println("   Group ID: io.getstream")
    println("   Artifact ID: $mavenArtifactId")
    println("   Version: ${project.version}")
    println("")
    println("   Main AAR: ${aarFile.absolutePath} (${aarFile.length()} bytes)")
    println("   Sources JAR: ${androidSourcesJar.archivePath()}")
    println("   Javadoc JAR: ${javadocJar.archivePath()}")
    println("")
    println("   Repositories: ${publishTargets.joinToString()}")
    println("   Signing: ${if (isSnapshot) "Disabled (SNAPSHOT)" else "Required"}")
    }
}

mavenPublishing {
    if ("central" in publishTargets) {
        publishToMavenCentral(automaticRelease = !isSnapshot)
    }

    coordinates(
        groupId = "io.getstream",
        artifactId = mavenArtifactId,
        version = project.version.toString()
    )

    pom {
        name.set(
            when {
                isRepackaged -> "WebRTC Android Repackaged"
                isAudioOnly -> "WebRTC Android Audio Only"
                isAudioOnlyRepackaged -> "WebRTC Android Audio Only Repackaged"
                else -> "WebRTC Android"
            }
        )
        description.set(
            when {
                isRepackaged -> "WebRTC library for Android (io.getstream.webrtc)"
                isAudioOnly -> "Audio-only WebRTC library for Android"
                isAudioOnlyRepackaged -> "Audio-only WebRTC library for Android (io.getstream.webrtc)"
                else -> "WebRTC library for Android"
            }
        )
        url.set("https://github.com/GetStream/stream-video-android-webrtc")

        licenses {
            license {
                name.set("The BSD 3-Clause License")
                url.set("https://opensource.org/licenses/BSD-3-Clause")
            }
        }

        developers {
            developer {
                id.set("getstream")
                name.set("GetStream")
                email.set("support@getstream.io")
            }
        }

        scm {
            connection.set("scm:git:git://github.com/GetStream/stream-video-android-webrtc.git")
            developerConnection.set("scm:git:ssh://github.com:GetStream/stream-video-android-webrtc.git")
            url.set("https://github.com/GetStream/stream-video-android-webrtc")
        }
    }
}

// Manually create the publication to include the pre-built AAR because that's not configurable
// through the maven.publish plugin.
if ("streamRepo" in publishTargets) {
    publishing {
        repositories {
            maven {
                name = "streamRepoStaging"
                url = layout.buildDirectory.dir("staged-repo").get().asFile.toURI()
            }
        }
    }
}

afterEvaluate {
    publishing {
        publications.create<MavenPublication>("prebuitltAar") {
            // Add pre-built AAR and the sources/javadoc jars
            if (prebuiltAarComponent != null) {
                from(prebuiltAarComponent)
                pom.packaging = "aar"
            } else {
                artifact(aarFile) { builtBy(prepareAar) }
            }
            artifact(androidSourcesJar)
            artifact(javadocJar)
        }
    }

    // Configure signing conditionally using standard Gradle signing plugin
    if (!isSnapshot) {
        signing {
            sign(publishing.publications)
        }
    }
}

tasks.named("publish") {
    dependsOn("verifyAar")
}
