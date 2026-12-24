import javax.inject.Inject

plugins {
    id("com.vanniktech.maven.publish") version "0.37.0"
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
val aarFile = file("artifacts/$aarFileName")

tasks.register("verifyAar") {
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
    // This project only contains pre-built AAR artifacts, no source code
    // Create an empty sources jar to satisfy Maven Central requirements.
    // Leave the other variants' AARs out when they are in the repo too.
    from(file("artifacts/"))
    exclude(variantAars.values - aarFileName)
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
    dependsOn(androidSourcesJar, javadocJar)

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
                artifact(aarFile)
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
