//! RustAegis-virtualized GPAK guards.
//!
//! Two format-critical helpers are compiled into polymorphic VM bytecode
//! (aegis_vm 0.2.x) so their logic never exists as plain native code:
//!
//! * ``gpak_guard_v3`` — the v3 header invariant check (deobfuscated "GPAK"
//!   magic + version + masked count).  The 4-byte GPAK constant and the
//!   count-unmasking XOR live only inside the encrypted, MBA-transformed
//!   bytecode.
//! * ``share_fold_word`` — the XOR fold of an 8-byte word of the three key
//!   shares (recombination step for D.3).  Called per-word by the
//!   ``unvpk_recombine`` (ord @8) and ``unvpk_keybuf`` (ord @9) exports so
//!   the recombination core is virtualized.
//!
//! The aegis_vm macro only accepts scalar params/returns, so all work is done
//! on packed ``u64`` words; byte layouts follow GPAK's little-endian format.

use aegis_vm::vm_protect;

/// LE-packed ASCII "GPAK" as a u32, used only by tests (the VM function embeds
/// the same constant in its own bytecode instead).
#[cfg(test)]
const GPAK_LE32: u64 = 0x4B415047;

/// Shared-key word fold (a ^ b ^ c), virtualized so the XOR of the three key
/// shares is performed by the interpreter instead of native ALU.
#[vm_protect(level = "paranoid")]
pub fn share_fold_word(a: u64, b: u64, c: u64) -> u64 {
    a ^ b ^ c
}

/// Verify a GPAK v3 header invariant and unmask the entry count entirely
/// inside the VM.
///
/// * ``magic``   — low 32 bits hold the on-disk (key-masked) magic bytes.
/// * ``version`` — version field read from disk.
/// * ``k_word``  — low 32 bits hold ``k[0..4]`` (the masking bytes).
/// * ``ke_word`` — low 32 bits hold ``ke[0..4]`` (the count-mask bytes).
/// * ``count_masked`` — the on-disk masked entry count.
///
/// Returns ``0`` on failure (no valid u32 count is ever zero because the
/// packer refuses empty archives) and ``(1u64 << 32) | count`` on success.
#[vm_protect(level = "paranoid")]
pub fn gpak_guard_v3(
    magic: u64,
    version: u64,
    k_word: u64,
    ke_word: u64,
    count_masked: u64,
) -> u64 {
    let m = magic ^ (k_word & 0xFFFF_FFFF);
    let mut flag: u64 = 0;
    if m == 0x4B415047 {
        if version == 3 {
            let count = (count_masked ^ (ke_word & 0xFFFF_FFFF)) & 0xFFFF_FFFF;
            flag = (1u64 << 32) | count;
        }
    }
    flag
}

#[cfg(test)]
mod tests {
    use super::*;

    fn native_fold(a: u64, b: u64, c: u64) -> u64 {
        a ^ b ^ c
    }

    #[test]
    fn fold_matches_native_xor() {
        let words = [
            (0u64, 0u64, 0u64),
            (1u64, 2u64, 3u64),
            (0xDEAD_BEEF_u64, 0xCAFE_F00D_u64, 0x0BAD_F00D_u64),
            (0xFFFF_FFFF_FFFF_FFFF, 0x0, 0xFFFF_FFFF_FFFF_FFFF),
            (0x1234_5678_9ABC_DEF0, 0xFEDC_BA98_7654_3210, 0xAAAAAAAA_AAAAAAAA),
        ];
        for (a, b, c) in words {
            assert_eq!(share_fold_word(a, b, c), native_fold(a, b, c));
        }
    }

    #[test]
    fn share_fold_round_trip() {
        let a = 0xA0A0_A0A0_A0A0_A0A0;
        let b = 0xB0B0_B0B0_B0B0_B0B0;
        let c = 0xC0C0_C0C0_C0C0_C0C0;
        let key = share_fold_word(a, b, c);
        assert_eq!(share_fold_word(a, b, key), c);
    }

    #[test]
    fn guard_v3_accepts_correct_header() {
        let k_word = 0x1A2B_3C4D;
        // (GPAK ^ k)[0..4] as disk magic
        let magic = GPAK_LE32 ^ k_word;
        let ke_word = 0x5E6F_7081;
        let count = 1234u32;
        let count_masked = (count as u32) ^ (ke_word as u32);
        assert_eq!(
            gpak_guard_v3(magic, 3, k_word, ke_word, count_masked as u64),
            (1u64 << 32) | count as u64
        );
    }

    #[test]
    fn guard_v3_rejects_wrong_key_and_version() {
        let k_word = 0x1A2B_3C4D;
        let magic = GPAK_LE32 ^ k_word;
        let ke_word = 0x5E6F_7081;
        assert_eq!(gpak_guard_v3(magic, 3, 0xDEAD_BEEF, ke_word, 0x1234_5678), 0);
        assert_eq!(gpak_guard_v3(magic, 2, k_word, ke_word, 0x1234_5678), 0);
        assert_eq!(gpak_guard_v3(0, 3, k_word, ke_word, 0x1234_5678), 0);
    }

    #[test]
    fn guard_never_returns_zero_for_valid_count() {
        let k_word = 0x1A2B_3C4D;
        let ke_word = 0x5E6F_7081;
        for count in 0u32..=3 {
            let magic = GPAK_LE32 ^ k_word;
            let count_masked = count ^ (ke_word as u32);
            let guard = gpak_guard_v3(magic, 3, k_word, ke_word, count_masked as u64);
            assert_ne!(guard, 0);
            assert_eq!((guard & 0xFFFF_FFFF) as u32, count);
        }
    }
}