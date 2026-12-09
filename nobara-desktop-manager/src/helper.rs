//! The helper's commands, run as root:
//!
//! - `plan DESKTOP`: resolve and download the switch, check it, keep it
//! - `apply DESKTOP [--restart]`: start the switch service and follow it
//! - `run DESKTOP [--restart]`: the switch service itself
//! - `discard`: forget a plan (and its downloaded packages)

use crate::plan::{self, Lists, Summary, SwitchResult};
use crate::system::{self, Env, SWITCH_UNIT};
use crate::Desktop;
use std::fs::{self, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::process::{Command, Stdio};
use std::time::Duration;

/// The line that carries the plan to the app: `NDM-PLAN <summary json>`
pub const PLAN_PREFIX: &str = "NDM-PLAN ";
/// The line that carries the result to the app: `NDM-RESULT <result json>`
pub const RESULT_PREFIX: &str = "NDM-RESULT ";
/// A plan older than this must be made again
pub const PLAN_MAX_AGE: u64 = 24 * 60 * 60;

fn state_dir(env: &Env) -> Result<(), String> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o755)
        .create(&env.state_dir)
        .map_err(|error| format!("Could not create {}: {error}", env.state_dir.display()))
}

/// Removes the plan and its downloaded packages
pub fn discard(env: &Env) -> Result<(), String> {
    let _ = fs::remove_file(env.summary_file());
    match fs::remove_dir_all(env.store_dir()) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(format!("Could not remove {}: {error}", env.store_dir().display())),
    }
}

/// Works out, downloads and checks the switch to `target`. DNF's output
/// streams to `out`; the last line is the plan ([`PLAN_PREFIX`]). Nothing
/// on the system changes.
pub fn plan(env: &Env, target: Desktop, out: &mut dyn Write) -> Result<Summary, String> {
    if switch_running(env) {
        return Err("A desktop switch is already running.".to_string());
    }
    let lists = Lists::load(&env.data_dir)?;
    let installed = system::installed_names(env)?;
    let _ = writeln!(out, "Checking which packages must stay…");
    let protected = system::protected_names(env, &lists.protected, &installed)?;
    let request = plan::request(target, &installed, &lists, &protected);
    state_dir(env)?;
    discard(env)?;

    let mut summary = Summary {
        target: target.id().to_string(),
        created: system::now(),
        leaving: request.leaving.iter().map(|desktop| desktop.id().to_string()).collect(),
        transaction: false,
        install: Vec::new(),
        remove: Vec::new(),
        kept: request.kept.clone(),
        login_from: system::current_login_unit(env),
        login_to: target.login_units()[0].to_string(),
    };
    if !request.is_empty(&installed) {
        let _ = writeln!(out, "Downloading {} and working out what to remove…", target.name());
        let args = plan::dnf_store_args(&request, &protected, &env.store_dir());
        let status = Command::new(&env.dnf)
            .args(&args)
            .stdin(Stdio::null())
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit())
            .status()
            .map_err(|error| format!("Could not run {}: {error}", env.dnf.display()))?;
        let _ = out.flush();
        if !status.success() {
            let _ = discard(env);
            return Err(format!(
                "DNF could not prepare the switch to {} (exit status {status}). Nothing was changed.",
                target.name()
            ));
        }
        // DNF stores nothing when there is nothing to do
        let stored = env.store_dir().join("transaction.json");
        let outcome = match fs::read_to_string(&stored) {
            Ok(text) => plan::outcome(&plan::parse_transaction(&text)?),
            Err(_) => plan::Outcome::default(),
        };
        if let Err(error) = plan::check(&outcome, target, &installed, &protected, &lists.protected) {
            let _ = discard(env);
            return Err(format!("{error} Nothing was changed."));
        }
        if !outcome.install.is_empty() {
            // Only root may change the packages between this check and the
            // switch
            let _ = fs::set_permissions(env.store_dir(), fs::Permissions::from_mode(0o700));
            let _ = writeln!(out, "Checking package signatures…");
            if let Err(error) = system::check_signatures(env, &env.store_dir().join("packages")) {
                let _ = discard(env);
                return Err(format!("{error} Nothing was changed."));
            }
        }
        summary.transaction = !(outcome.install.is_empty() && outcome.remove.is_empty());
        summary.install = outcome.install;
        summary.remove = outcome.remove;
    }
    if let Some(unit) = system::login_unit_for(env, target) {
        summary.login_to = unit.to_string();
    }
    if !summary.transaction && summary.login_from.as_deref() == Some(summary.login_to.as_str()) {
        let _ = discard(env);
        return Err(format!("{} is already the only desktop, with its own login screen.", target.name()));
    }
    let json = serde_json::to_string(&summary).map_err(|error| error.to_string())?;
    fs::write(env.summary_file(), &json)
        .map_err(|error| format!("Could not write {}: {error}", env.summary_file().display()))?;
    let _ = fs::set_permissions(env.summary_file(), fs::Permissions::from_mode(0o644));
    let _ = writeln!(out, "{PLAN_PREFIX}{json}");
    Ok(summary)
}

/// The stored plan for `target`, if it is recent enough to run
fn stored_plan(env: &Env, target: Desktop) -> Result<Summary, String> {
    let text = fs::read_to_string(env.summary_file())
        .map_err(|_| "There is no prepared switch. Prepare it again.".to_string())?;
    let summary: Summary = serde_json::from_str(&text).map_err(|error| format!("The prepared switch is unreadable: {error}"))?;
    if summary.target != target.id() {
        return Err(format!(
            "The prepared switch is for {}, not {}. Prepare it again.",
            Desktop::from_id(&summary.target).map_or(summary.target.clone(), |desktop| desktop.name().to_string()),
            target.name()
        ));
    }
    if system::now().saturating_sub(summary.created) > PLAN_MAX_AGE {
        return Err("The prepared switch is more than a day old. Prepare it again.".to_string());
    }
    if summary.transaction && !env.store_dir().join("transaction.json").exists() {
        return Err("The prepared switch's packages are missing. Prepare it again.".to_string());
    }
    Ok(summary)
}

fn switch_running(env: &Env) -> bool {
    system::output(&env.systemctl, &["is-active", SWITCH_UNIT])
        .map(|state| matches!(state.trim(), "active" | "activating" | "deactivating"))
        .unwrap_or(false)
}

fn read_result(env: &Env) -> Option<SwitchResult> {
    serde_json::from_str(&fs::read_to_string(env.result_file()).ok()?).ok()
}

/// Starts the switch service for the prepared plan and follows its log on
/// `out` until it ends. The service keeps going if this process (or the
/// user's session) ends first.
pub fn apply(env: &Env, target: Desktop, restart: bool, out: &mut dyn Write) -> Result<SwitchResult, String> {
    stored_plan(env, target)?;
    if switch_running(env) {
        return Err("A desktop switch is already running.".to_string());
    }
    let _ = fs::remove_file(env.result_file());
    let start = fs::metadata(&env.log_file).map_or(0, |meta| meta.len());
    let helper = env.helper.display().to_string();
    let mut args = vec![
        format!("--unit={SWITCH_UNIT}"),
        "--description=Nobara desktop switch".to_string(),
        "--collect".to_string(),
        "--quiet".to_string(),
        helper,
        "run".to_string(),
        target.id().to_string(),
    ];
    if restart {
        args.push("--restart".to_string());
    }
    let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();
    system::output(&env.systemd_run, &arg_refs).map_err(|error| format!("Could not start the switch: {error}"))?;
    follow(env, start, out)
}

/// Copies the log to `out` from byte `start` until the switch service writes
/// its result, or stops without one
fn follow(env: &Env, start: u64, out: &mut dyn Write) -> Result<SwitchResult, String> {
    let mut position = start;
    let mut idle_checks = 0;
    loop {
        if let Ok(mut file) = fs::File::open(&env.log_file) {
            if file.seek(SeekFrom::Start(position)).is_ok() {
                let mut buffer = Vec::new();
                if let Ok(read) = file.read_to_end(&mut buffer) {
                    position += read as u64;
                    let _ = out.write_all(&buffer);
                    let _ = out.flush();
                }
            }
        }
        if let Some(result) = read_result(env) {
            let json = serde_json::to_string(&result).unwrap_or_default();
            let _ = writeln!(out, "{RESULT_PREFIX}{json}");
            return if result.ok { Ok(result) } else { Err(result.message) };
        }
        if switch_running(env) {
            idle_checks = 0;
        } else {
            // Give a just-started or just-ended service time to show up or to
            // write its result
            idle_checks += 1;
            if idle_checks > 20 {
                return Err(format!(
                    "The switch stopped without finishing. See {}.",
                    env.log_file.display()
                ));
            }
        }
        std::thread::sleep(Duration::from_millis(env.poll_ms));
    }
}

/// Writes the switch's result where `apply` and the app look for it
fn finish(env: &Env, target: Desktop, ok: bool, message: String, restarting: bool, log: &mut dyn Write) -> SwitchResult {
    let result = SwitchResult {
        target: target.id().to_string(),
        ok,
        message,
        finished: system::now(),
        restarting,
    };
    let _ = writeln!(log, "{}", result.message);
    if let Ok(json) = serde_json::to_string(&result) {
        let _ = fs::write(env.result_file(), json);
        let _ = fs::set_permissions(env.result_file(), fs::Permissions::from_mode(0o644));
    }
    // Users whose session ended with the old login screen see this on their
    // text consoles
    let _ = Command::new(&env.wall)
        .arg(format!("Nobara Desktop Manager: {}", result.message))
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
    result
}

/// The switch service: runs the stored transaction, then switches the login
/// screen. Everything goes to the log file.
pub fn run(env: &Env, target: Desktop, restart: bool) -> SwitchResult {
    let mut log: Box<dyn Write> = match OpenOptions::new().create(true).append(true).open(&env.log_file) {
        Ok(file) => Box::new(file),
        Err(_) => Box::new(std::io::sink()),
    };
    let _ = writeln!(log, "\n=== Switching to {} ===", target.name());
    let summary = match stored_plan(env, target) {
        Ok(summary) => summary,
        Err(error) => return finish(env, target, false, error, false, &mut log),
    };
    if summary.transaction {
        let _ = writeln!(
            log,
            "Installing {} packages and removing {}. Your desktop may close when its login screen is removed; the switch keeps going.",
            summary.install.len(),
            summary.remove.len()
        );
        let _ = log.flush();
        let store = env.store_dir().display().to_string();
        let log_out = OpenOptions::new().create(true).append(true).open(&env.log_file);
        let (stdout, stderr) = match log_out.and_then(|file| Ok((file.try_clone()?, file))) {
            Ok((a, b)) => (Stdio::from(a), Stdio::from(b)),
            Err(_) => (Stdio::null(), Stdio::null()),
        };
        let status = Command::new(&env.dnf)
            .args(["-y", "replay", &store])
            .stdin(Stdio::null())
            .stdout(stdout)
            .stderr(stderr)
            .status();
        let ok = matches!(&status, Ok(status) if status.success());
        if !ok {
            system::repair_login(env, target, &mut log);
            let _ = discard(env);
            let detail = match status {
                Ok(status) => format!("exit status {status}"),
                Err(error) => error.to_string(),
            };
            return finish(
                env,
                target,
                false,
                format!(
                    "The package changes for {} failed ({detail}). See {}.",
                    target.name(),
                    env.log_file.display()
                ),
                false,
                &mut log,
            );
        }
    }
    let login = system::switch_login(env, target, &mut log);
    system::desktop_setup(env, target, &mut log);
    let _ = discard(env);
    match login {
        Ok(unit) => {
            let restarting = restart;
            let message = if restarting {
                format!(
                    "Switched to {} ({}). Restarting in {} seconds.",
                    target.name(),
                    crate::login_unit_name(&unit),
                    env.restart_delay
                )
            } else {
                format!(
                    "Switched to {} ({}). Restart the computer to use it.",
                    target.name(),
                    crate::login_unit_name(&unit)
                )
            };
            let result = finish(env, target, true, message, restarting, &mut log);
            if restarting {
                let _ = log.flush();
                std::thread::sleep(Duration::from_secs(env.restart_delay));
                system::logged(&mut log, &env.systemctl, &["reboot"]);
            }
            result
        }
        Err(error) => finish(
            env,
            target,
            false,
            format!("{} is installed, but: {error}.", target.name()),
            false,
            &mut log,
        ),
    }
}

/// The helper's command line. Returns the exit code.
pub fn main_with(env: &Env, args: &[String], out: &mut dyn Write) -> i32 {
    let words: Vec<&str> = args.iter().map(String::as_str).collect();
    let desktop = |id: &str| {
        Desktop::from_id(id).ok_or_else(|| format!("Unknown desktop '{id}' (tessel, kde or gnome)"))
    };
    let result = match words.as_slice() {
        ["plan", id] => desktop(id).and_then(|target| plan(env, target, out).map(|_| ())),
        ["apply", id] => desktop(id).and_then(|target| apply(env, target, false, out).map(|_| ())),
        ["apply", id, "--restart"] => desktop(id).and_then(|target| apply(env, target, true, out).map(|_| ())),
        ["run", id] => desktop(id).map(|target| run(env, target, false)).and_then(ok_or_message),
        ["run", id, "--restart"] => desktop(id).map(|target| run(env, target, true)).and_then(ok_or_message),
        ["discard"] => discard(env),
        _ => {
            let _ = writeln!(
                out,
                "Usage: nobara-desktop-manager-helper plan|apply|run DESKTOP [--restart] | discard\nDESKTOP: tessel, kde or gnome"
            );
            return 2;
        }
    };
    match result {
        Ok(()) => 0,
        Err(error) => {
            let _ = writeln!(out, "Error: {error}");
            1
        }
    }
}

fn ok_or_message(result: SwitchResult) -> Result<(), String> {
    if result.ok {
        Ok(())
    } else {
        Err(result.message)
    }
}
