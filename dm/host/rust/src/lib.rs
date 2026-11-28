//! The host's Rust code: the parts that read data the game's SDK or a mod's author wrote, with every read bounded. One static library (dm/host/rust.mk); each
//! module's C side is declared in its header (audren_rs.h, mods_rs.h; the texture code's in dm/gfx: nvn_tex.h, nvn_deswizzle.h). Rules: docs/development.md, "Rust in the host".
//!
//! The modules that talk to C, the only ones allowed unsafe code: audren_ffi, mods_ffi, tex_ffi, log, sys.
#![cfg_attr(not(test), no_std)] // the unit tests run with std (cargo test, cargo miri test)

mod audren;
mod audren_ffi;
mod log;
mod mods;
mod mods_ffi;
mod swizzle;
mod sys;
mod tex;
mod tex_ffi;
#[cfg(test)]
mod tex_props;
