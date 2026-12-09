//! The privileged half of Nobara Desktop Manager, run through pkexec (and,
//! for `run`, as the transient switch service). See `ndm::helper`.

use std::process::ExitCode;

fn effective_uid() -> Option<u32> {
    let status = std::fs::read_to_string("/proc/self/status").ok()?;
    let line = status.lines().find(|line| line.starts_with("Uid:"))?;
    line.split_whitespace().nth(2)?.parse().ok()
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if effective_uid() != Some(0) {
        eprintln!("nobara-desktop-manager-helper must run as root (through pkexec)");
        return ExitCode::from(2);
    }
    let env = ndm::system::Env::system();
    let mut out = std::io::stdout();
    let code = ndm::helper::main_with(&env, &args, &mut out);
    ExitCode::from(code as u8)
}
