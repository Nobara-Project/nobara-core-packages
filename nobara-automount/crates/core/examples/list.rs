//! Read-only smoke test: enumerate block devices via the udisks client and
//! print what we decoded. Proves the zbus proxies, property decoding and
//! Configuration parsing work against the live udisks2 daemon. Performs no
//! mounts and writes no configuration, so it needs no authentication.
//!
//!     cargo run -p nobara-mount-core --example list

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let udisks = nobara_mount_core::udisks::Udisks::system()?;
    let mut devices = udisks.list_devices()?;
    devices.sort_by(|a, b| a.device.cmp(&b.device));

    println!("{:<14} {:<9} {:<7} {:<5} {:<5} {}", "DEVICE", "USAGE", "FSTYPE", "FS?", "ENC?", "UUID / MOUNT / MANAGED");
    for d in devices {
        if d.uuid.is_empty() && d.usage.is_empty() {
            continue; // skip bare disks / empty slots for readability
        }
        println!(
            "{:<14} {:<9} {:<7} {:<5} {:<6} uuid={} mounts={:?} fstab={:?}",
            d.device,
            d.usage,
            d.fstype,
            d.has_filesystem,
            if d.is_encrypted {
                if d.is_locked { "lock" } else { "unlock" }
            } else {
                "-"
            },
            if d.uuid.is_empty() { "-" } else { &d.uuid },
            d.mount_points,
            d.fstab_state,
        );
        if d.is_encrypted {
            println!("                 \\- crypttab(auto-unlock)={:?}", d.crypttab_state);
        }
    }
    Ok(())
}
