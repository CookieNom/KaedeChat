fn main() {
    println!("cargo:rerun-if-changed=native");
    match std::env::var("CARGO_CFG_TARGET_OS").as_deref() {
        Ok("windows") => {
            cc::Build::new().file("native/tpm.c").compile("cache_wrap");
            println!("cargo:rustc-link-lib=ncrypt");
        }
        Ok("macos") => {
            cc::Build::new()
                .file("native/enclave.m")
                .flag("-fobjc-arc")
                .compile("cache_wrap");
            println!("cargo:rustc-link-lib=framework=Security");
            println!("cargo:rustc-link-lib=framework=Foundation");
        }
        _ => {}
    }
}
