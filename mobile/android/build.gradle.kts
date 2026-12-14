allprojects {
    repositories {
        exclusiveContent {
            forRepository { maven { url = uri(rootProject.file("../native/webrtc/android")) } }
            filter { includeGroup("chat.kaede") }
        }
        google()
        maven { url = uri("https://maven-central.storage-download.googleapis.com/maven2") }
        mavenCentral()
    }
    configurations.configureEach {
        resolutionStrategy.dependencySubstitution {
            substitute(module("io.github.webrtc-sdk:android"))
                .using(module("chat.kaede:webrtc:150.7871.06-kaede-video.1"))
                .because("Encrypted AV1 requires Kaede's patched native cryptor")
        }
    }
}

val newBuildDir: Directory =
    rootProject.layout.buildDirectory
        .dir("../../build")
        .get()
rootProject.layout.buildDirectory.value(newBuildDir)

subprojects {
    val newSubprojectBuildDir: Directory = newBuildDir.dir(project.name)
    project.layout.buildDirectory.value(newSubprojectBuildDir)
}
subprojects {
    project.evaluationDependsOn(":app")
}

tasks.register<Delete>("clean") {
    delete(rootProject.layout.buildDirectory)
}
