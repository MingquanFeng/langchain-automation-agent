//! 阿序 · Axu 桌面应用入口与 Python sidecar 生命周期管理。

use serde::Serialize;
use std::{
    fs::{self, File, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    path::PathBuf,
    process::Stdio,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    thread,
    time::{Duration, Instant},
};
use tauri::{
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
    Manager, State,
};
use tauri_plugin_shell::{
    process::{CommandChild, CommandEvent},
    ShellExt,
};

// Tauri places externalBin sidecars next to the main executable inside the app bundle.
const SIDECAR_NAME: &str = "automation-agent-runtime";
// PyInstaller one-file sidecars can take longer to unpack on a cold launch.
const HEALTH_TIMEOUT: Duration = Duration::from_secs(90);

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct RuntimeInfo {
    service_url: String,
    access_token: String,
    #[serde(skip)]
    readiness: String,
    config_path: String,
    log_path: String,
    working_directory: PathBuf,
    working_directories: Vec<PathBuf>,
    status: String,
    error: Option<String>,
    host_pid: u32,
    sidecar_pid: Option<u32>,
    app_home: PathBuf,
    is_test_instance: bool,
}

struct RuntimeState {
    info: Mutex<RuntimeInfo>,
    child: Mutex<Option<CommandChild>>,
    log_file: Mutex<File>,
    app_home: PathBuf,
    started_at: Mutex<Instant>,
    exited: AtomicBool,
    stopping: AtomicBool,
    background_scheduler_enabled: AtomicBool,
}

impl RuntimeState {
    fn info(&self) -> RuntimeInfo {
        self.info.lock().expect("runtime info mutex poisoned").clone()
    }

    fn log(&self, line: &str) {
        if let Ok(mut file) = self.log_file.lock() {
            let _ = writeln!(file, "{line}");
            let _ = file.flush();
        }
    }

    fn log_output(&self, bytes: &[u8]) {
        if let Ok(mut file) = self.log_file.lock() {
            let _ = file.write_all(bytes);
            if !bytes.ends_with(b"\n") {
                let _ = file.write_all(b"\n");
            }
            let _ = file.flush();
        }
    }

    fn fail(&self, message: String) {
        let mut info = self.info.lock().expect("runtime info mutex poisoned");
        info.status = "failed".into();
        info.error = Some(message.clone());
        self.log(&format!("桌面运行时启动失败：{message}"));
    }
}

#[tauri::command]
fn runtime_info(state: State<'_, Arc<RuntimeState>>) -> RuntimeInfo {
    let current = state.info();
    if current.status != "starting" {
        return current;
    }

    if !state.exited.load(Ordering::Acquire)
        && health_check(&current.service_url, &current.readiness)
    {
        let mut info = state.info.lock().expect("runtime info mutex poisoned");
        if info.status == "starting" && info.readiness == current.readiness {
            info.status = "ready".into();
            info.error = None;
            state.log(&format!("Agent 服务已就绪：{}", info.service_url));
        }
        return info.clone();
    }

    let started_at = *state
        .started_at
        .lock()
        .expect("runtime start time mutex poisoned");
    if started_at.elapsed() > HEALTH_TIMEOUT && !state.exited.load(Ordering::Acquire) {
        state.fail(format!(
            "等待本机服务超过 {} 秒；请查看启动日志。",
            HEALTH_TIMEOUT.as_secs()
        ));
    }
    state.info()
}

#[tauri::command]
fn read_runtime_log(state: State<'_, Arc<RuntimeState>>) -> Result<String, String> {
    let path = PathBuf::from(&state.info().log_path);
    let mut file =
        File::open(&path).map_err(|error| format!("无法读取启动日志：{error}"))?;
    let length = file
        .metadata()
        .map_err(|error| format!("无法读取日志信息：{error}"))?
        .len();
    let offset = length.saturating_sub(24 * 1024);
    use std::io::{Seek, SeekFrom};
    file.seek(SeekFrom::Start(offset))
        .map_err(|error| format!("无法定位日志：{error}"))?;
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes)
        .map_err(|error| format!("无法读取启动日志：{error}"))?;
    Ok(String::from_utf8_lossy(&bytes).into_owned())
}

#[tauri::command]
fn restart_runtime(
    app: tauri::AppHandle,
    state: State<'_, Arc<RuntimeState>>,
) -> Result<(), String> {
    stop_runtime(state.inner());
    start_runtime(&app, state.inner())
}

// 首次启动或升级时兼容旧的一行配置。返回活动目录以及侧栏应保留的完整清单。
fn read_working_directories(
    settings_path: &std::path::Path,
    default_working_directory: &std::path::Path,
) -> Result<(PathBuf, Vec<PathBuf>), String> {
    let mut working_directories = Vec::new();
    let saved = fs::read_to_string(settings_path).unwrap_or_default();
    for line in saved.lines().filter(|line| !line.is_empty()) {
        let path = PathBuf::from(line);
        // 暂未挂载的外置目录仍保留入口；启动时选第一个可用目录。
        let path = fs::canonicalize(&path).unwrap_or(path);
        if !working_directories.contains(&path) {
            working_directories.push(path);
        }
    }
    let working_directory = working_directories
        .iter()
        .find(|path| path.is_dir())
        .cloned()
        .unwrap_or(fs::canonicalize(default_working_directory).map_err(|error| {
            format!("无法确定默认工作目录：{error}")
        })?);
    if !working_directories.contains(&working_directory) {
        working_directories.push(working_directory.clone());
    }
    Ok((working_directory, working_directories))
}

// 把最近选中的目录置顶，保存成功后宿主才切换内存状态和文件工具的目录。
fn save_working_directory(
    settings_path: &std::path::Path,
    previous: &[PathBuf],
    path: &std::path::Path,
) -> Result<Vec<PathBuf>, String> {
    let mut directories = previous.to_vec();
    directories.retain(|saved| saved != path);
    directories.insert(0, path.to_path_buf());
    persist_working_directories(settings_path, &directories)?;
    Ok(directories)
}

// 只从快捷目录清单移除路径；它不删除目录内容，也不允许移除正在使用的目录。
fn remove_saved_working_directory(
    settings_path: &std::path::Path,
    previous: &[PathBuf],
    active: &std::path::Path,
    path: &std::path::Path,
) -> Result<Vec<PathBuf>, String> {
    if path == active {
        return Err("当前工作目录不能从列表移除。".into());
    }
    if !previous.iter().any(|saved| saved == path) {
        return Err("该目录不在已保存列表中。".into());
    }
    let directories: Vec<PathBuf> = previous
        .iter()
        .filter(|saved| *saved != path)
        .cloned()
        .collect();
    persist_working_directories(settings_path, &directories)?;
    Ok(directories)
}

// 原子保存目录清单，避免应用退出或磁盘写入失败时留下半份配置。
fn persist_working_directories(
    settings_path: &std::path::Path,
    directories: &[PathBuf],
) -> Result<(), String> {
    use std::fmt::Write as _;

    let mut contents = String::new();
    for directory in directories {
        let _ = writeln!(contents, "{}", directory.display());
    }
    write_private_config(settings_path, &contents)
        .map_err(|error| error.replace("模型配置", "工作目录"))
}

#[cfg(test)]
mod workspace_tests {
    use super::*;

    #[test]
    fn model_settings_are_private_atomic_and_survive_restart() {
        let directory = std::env::temp_dir().join(format!("axu-model-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&directory);
        fs::create_dir_all(&directory).unwrap();
        let path = directory.join(".env");
        write_private_config(&path, "LLM_PROVIDER=openai\nLLM_MODEL=old\nLLM_BASE_URL=\nLLM_API_KEY=\nOTHER=keep\n").unwrap();

        let saved = save_model_settings_file(&path, "deepseek", "deepseek-chat", "", "test-only-secret").unwrap();
        assert_eq!(saved.provider, "deepseek");
        assert_eq!(saved.model, "deepseek-chat");
        assert!(saved.has_api_key);
        let changed = save_model_settings_file(&path, "deepseek", "deepseek-reasoner", "", "").unwrap();
        assert_eq!(changed.model, "deepseek-reasoner");
        assert!(save_model_settings_file(&path, "openai", "different", "", "").is_err());
        assert!(save_model_settings_file(&path, "deepseek", "different", "http://remote.test/v1", "new-key").is_err());
        let original = fs::read_to_string(&path).unwrap();
        assert!(original.contains("OTHER=keep"));
        assert!(original.contains("LLM_API_KEY=test-only-secret"));
        assert!(!original.contains("LLM_MODEL=old"));
        migrate_legacy_model_defaults(&path).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), original);
        assert_eq!(read_model_settings_file(&path).unwrap().model, "deepseek-reasoner");
        let stepfun = save_model_settings_file(&path, "stepfun", "step-3.5-flash", "", "test-stepfun-key").unwrap();
        assert_eq!(stepfun.provider, "stepfun");
        assert_eq!(stepfun.model, "step-3.5-flash");
        let mimo = save_model_settings_file(&path, "mimo", "mimo-v2.6-flash", "", "test-mimo-key").unwrap();
        assert_eq!(mimo.provider, "mimo");
        assert_eq!(mimo.model, "mimo-v2.6-flash");
        let with_fast = save_fast_model_settings_file(&path, "deepseek", "deepseek-chat", "").unwrap();
        assert_eq!(with_fast.fast_provider, "deepseek");
        assert_eq!(with_fast.fast_model, "deepseek-chat");
        let cleared_fast = save_fast_model_settings_file(&path, "", "", "").unwrap();
        assert_eq!(cleared_fast.fast_model, "");
        assert_eq!(fs::read_dir(&directory).unwrap().count(), 1);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        }
        fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn old_selection_and_new_directories_survive_restart() {
        // 用两个真实存在的目录模拟系统选择框，只在临时目录写一份配置。
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let a = fs::canonicalize(root.join("src")).unwrap();
        let b = fs::canonicalize(root.join("icons")).unwrap();
        let settings = std::env::temp_dir().join(format!("axu-directory-test-{}.txt", std::process::id()));
        fs::write(&settings, a.to_str().unwrap()).unwrap();
        let (old_active, old_list) = read_working_directories(&settings, &root).unwrap();
        save_working_directory(&settings, &old_list, &b).unwrap();
        let (after_restart, saved) = read_working_directories(&settings, &root).unwrap();
        save_working_directory(&settings, &saved, &a).unwrap();
        let (switched_back, final_list) = read_working_directories(&settings, &root).unwrap();
        fs::remove_file(settings).unwrap();

        assert_eq!(old_active, a);
        assert_eq!(after_restart, b);
        assert_eq!(switched_back, a);
        assert_eq!(final_list, [a, b]);
    }

    #[test]
    fn startup_credentials_rotate_and_health_checks_readiness() {
        let (token1, readiness1) = generate_startup_credentials().unwrap();
        let (token2, readiness2) = generate_startup_credentials().unwrap();

        assert_eq!(token1.len(), 64);
        assert_eq!(readiness1.len(), 64);
        assert!(token1.chars().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        assert_ne!(token1, readiness1);
        assert_ne!(token1, token2);
        assert_ne!(readiness1, readiness2);

        let valid_body = format!(r#"{{"status":"ok","scheduler":false,"readiness":"{readiness2}"}}"#);
        assert!(health_response_matches("HTTP/1.1 200 OK\r\n", &valid_body, &readiness2));
        assert!(!health_response_matches("HTTP/1.1 200 OK\r\n", &valid_body, &readiness1));
        assert!(!health_response_matches("HTTP/1.1 401 Unauthorized\r\n", &valid_body, &readiness2));
    }

    #[test]
    fn reveal_path_must_stay_inside_current_working_directory() {
        let base = std::env::temp_dir().join(format!("axu-reveal-test-{}", std::process::id()));
        let workspace = base.join("workspace");
        let saved_other = base.join("saved-other");
        let outside = base.join("outside");
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(workspace.join("out")).unwrap();
        fs::create_dir_all(&saved_other).unwrap();
        fs::create_dir_all(&outside).unwrap();

        let report = workspace.join("out/summary.md");
        let external = outside.join("secret.md");
        let other_report = saved_other.join("old-report.md");
        fs::write(&report, "# ok").unwrap();
        fs::write(&other_report, "# old").unwrap();
        fs::write(&external, "secret").unwrap();
        let canonical_workspace = fs::canonicalize(&workspace).unwrap();
        let validated = validate_reveal_path(report.to_str().unwrap(), &canonical_workspace).unwrap();
        assert_eq!(validated, fs::canonicalize(&report).unwrap());

        assert!(validate_reveal_path(external.to_str().unwrap(), &canonical_workspace).is_err());
        assert!(validate_reveal_path(other_report.to_str().unwrap(), &canonical_workspace).is_err());
        assert!(validate_reveal_path(workspace.to_str().unwrap(), &canonical_workspace).is_err());
        assert!(validate_reveal_path(workspace.join("missing.md").to_str().unwrap(), &canonical_workspace).is_err());

        #[cfg(unix)]
        {
            let link = workspace.join("escape.md");
            std::os::unix::fs::symlink(&external, &link).unwrap();
            assert!(validate_reveal_path(link.to_str().unwrap(), &canonical_workspace).is_err());
        }

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn desktop_settings_default_false_and_round_trip() {
        let base = std::env::temp_dir().join(format!("axu-desktop-settings-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();

        assert!(!read_desktop_settings_file(&base).background_scheduler_enabled);
        write_desktop_settings_file(&base, true).unwrap();
        assert!(read_desktop_settings_file(&base).background_scheduler_enabled);
        write_desktop_settings_file(&base, false).unwrap();
        assert!(!read_desktop_settings_file(&base).background_scheduler_enabled);

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn test_app_home_and_scheduler_isolation_helpers() {
        let fallback = PathBuf::from("/tmp/default-home");
        assert_eq!(resolve_app_home_from_override(None, fallback.clone()), fallback);
        assert_eq!(
            resolve_app_home_from_override(Some("/tmp/axu-test-home".into()), fallback.clone()),
            PathBuf::from("/tmp/axu-test-home")
        );
        assert!(effective_scheduler_enabled(true, true) == false);
        assert!(effective_scheduler_enabled(true, false) == true);
    }

}

#[tauri::command]
fn set_working_directory(
    path: String,
    state: State<'_, Arc<RuntimeState>>,
) -> Result<bool, String> {
    if path.trim().is_empty() || path.chars().any(char::is_control) {
        return Err("请选择有效的工作目录。".into());
    }
    let path = fs::canonicalize(path).map_err(|error| format!("无法访问所选目录：{error}"))?;
    if !path.is_dir() {
        return Err("所选路径不是文件夹。".into());
    }
    if path.to_str().is_none_or(|value| value.chars().any(char::is_control)) {
        return Err("目录路径无法保存，请选择名称可显示且不含控制字符的文件夹。".into());
    }

    {
        let mut info = state.info.lock().expect("runtime info mutex poisoned");
        if path == info.working_directory {
            return Ok(false);
        }
        let settings_path = state.app_home.join("working-directory.txt");
        info.working_directories = save_working_directory(&settings_path, &info.working_directories, &path)?;
        info.working_directory = path;
    }

    Ok(true)
}

#[tauri::command]
fn remove_working_directory(
    path: String,
    state: State<'_, Arc<RuntimeState>>,
) -> Result<Vec<String>, String> {
    if path.trim().is_empty() || path.chars().any(char::is_control) {
        return Err("请选择有效的工作目录。".into());
    }
    let path = PathBuf::from(path);
    let mut info = state.info.lock().expect("runtime info mutex poisoned");
    let settings_path = state.app_home.join("working-directory.txt");
    let directories = remove_saved_working_directory(
        &settings_path,
        &info.working_directories,
        &info.working_directory,
        &path,
    )?;
    info.working_directories = directories.clone();
    Ok(directories
        .iter()
        .map(|directory| directory.to_string_lossy().into_owned())
        .collect())
}

// 严格校验要定位的文件仍在已授权工作目录内，并先解析软链接避免越界跳出目录。
fn validate_reveal_path(path: &str, working_directory: &PathBuf) -> Result<PathBuf, String> {
    if path.trim().is_empty() || path.chars().any(char::is_control) {
        return Err("无效的文件路径。".into());
    }
    let target = fs::canonicalize(path).map_err(|error| format!("找不到要定位的文件：{error}"))?;
    if !target.is_file() {
        return Err("只能定位已生成的文件。".into());
    }
    let inside_workspace = fs::canonicalize(working_directory)
        .map(|root| target.starts_with(&root))
        .unwrap_or(false);
    if !inside_workspace {
        return Err("只能定位当前工作目录内的文件。".into());
    }
    Ok(target)
}

#[tauri::command]
fn reveal_workspace_file(path: String, state: State<'_, Arc<RuntimeState>>) -> Result<(), String> {
    let directory = state.info().working_directory;
    let target = validate_reveal_path(&path, &directory)?;
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg("-R")
            .arg(&target)
            .spawn()
            .map_err(|error| format!("无法在 Finder 中打开：{error}"))?;
        return Ok(());
    }
    #[cfg(target_os = "windows")]
    {
        let display_str = target.display().to_string();
        let clean_path = display_str.strip_prefix(r"\\?\").unwrap_or(&display_str);
        std::process::Command::new("explorer")
            .arg(format!("/select,{clean_path}"))
            .spawn()
            .map_err(|error| format!("无法在资源管理器中定位文件：{error}"))?;
        return Ok(());
    }
    #[cfg(target_os = "linux")]
    {
        let parent = target.parent().unwrap_or(&target);
        std::process::Command::new("xdg-open")
            .arg(parent)
            .spawn()
            .map_err(|error| format!("无法打开文件所在目录：{error}"))?;
        return Ok(());
    }
    #[cfg(not(any(target_os = "macos", target_os = "windows", target_os = "linux")))]
    {
        let _ = target;
        Err("当前平台暂不支持文件定位。".into())
    }
}

#[tauri::command]
fn open_external_url(url: String) -> Result<(), String> {
    let trimmed = url.trim();
    if !(trimmed.starts_with("http://") || trimmed.starts_with("https://"))
        || trimmed.chars().any(|c| c.is_control() || c.is_whitespace())
    {
        return Err("仅支持打开合法的 http:// 或 https:// 链接。".into());
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg(trimmed)
            .spawn()
            .map_err(|error| format!("无法打开默认浏览器：{error}"))?;
        return Ok(());
    }
    #[cfg(target_os = "windows")]
    {
        std::process::Command::new("cmd")
            .args(["/C", "start", "", trimmed])
            .spawn()
            .map_err(|error| format!("无法打开默认浏览器：{error}"))?;
        return Ok(());
    }
    #[cfg(target_os = "linux")]
    {
        std::process::Command::new("xdg-open")
            .arg(trimmed)
            .spawn()
            .map_err(|error| format!("无法打开默认浏览器：{error}"))?;
        return Ok(());
    }
    #[cfg(not(any(target_os = "macos", target_os = "windows", target_os = "linux")))]
    {
        let _ = trimmed;
        Err("当前平台暂不支持打开外部链接。".into())
    }
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct DesktopSettings {
    background_scheduler_enabled: bool,
}

fn desktop_settings_path(app_home: &std::path::Path) -> PathBuf {
    app_home.join("desktop-settings.json")
}

fn read_desktop_settings_file(app_home: &std::path::Path) -> DesktopSettings {
    let path = desktop_settings_path(app_home);
    let Ok(contents) = fs::read_to_string(path) else {
        return DesktopSettings { background_scheduler_enabled: false };
    };
    let enabled = contents.contains("\"backgroundSchedulerEnabled\":true")
        || contents.contains("\"backgroundSchedulerEnabled\": true");
    DesktopSettings {
        background_scheduler_enabled: enabled,
    }
}

fn write_desktop_settings_file(app_home: &std::path::Path, enabled: bool) -> Result<(), String> {
    let path = desktop_settings_path(app_home);
    let body = format!("{{\n  \"backgroundSchedulerEnabled\": {enabled}\n}}\n");
    write_private_config(&path, &body)
}

#[tauri::command]
fn get_desktop_settings(state: State<'_, Arc<RuntimeState>>) -> DesktopSettings {
    DesktopSettings {
        background_scheduler_enabled: state.background_scheduler_enabled.load(Ordering::Acquire),
    }
}

#[tauri::command]
fn save_desktop_settings(
    background_scheduler_enabled: bool,
    state: State<'_, Arc<RuntimeState>>,
) -> Result<DesktopSettings, String> {
    let effective = effective_scheduler_enabled(background_scheduler_enabled, is_test_instance_env());
    write_desktop_settings_file(&state.app_home, effective)?;
    state
        .background_scheduler_enabled
        .store(effective, Ordering::Release);
    state.log(&format!(
        "已更新桌面后台保活与定时调度授权：{}",
        if effective { "开启" } else { "关闭" }
    ));
    Ok(DesktopSettings {
        background_scheduler_enabled: effective,
    })
}

fn is_test_instance_env() -> bool {
    matches!(std::env::var("AXU_TEST_MODE").as_deref(), Ok("1") | Ok("true"))
        || matches!(std::env::var("AXU_DISABLE_SCHEDULER").as_deref(), Ok("1") | Ok("true"))
}

fn resolve_app_home_from_override(override_val: Option<String>, default_home: PathBuf) -> PathBuf {
    match override_val {
        Some(raw) if !raw.trim().is_empty() => PathBuf::from(raw.trim()),
        _ => default_home,
    }
}

fn effective_scheduler_enabled(requested: bool, test_or_disabled: bool) -> bool {
    if test_or_disabled {
        false
    } else {
        requested
    }
}

#[tauri::command]
fn get_autostart_enabled(app: tauri::AppHandle) -> Result<bool, String> {
    #[cfg(target_os = "macos")]
    {
        use tauri_plugin_autostart::ManagerExt;
        return app
            .autolaunch()
            .is_enabled()
            .map_err(|error| format!("无法读取开机启动状态：{error}"));
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = app;
        Err("当前平台暂不支持开机启动设置。".into())
    }
}

#[tauri::command]
fn set_autostart_enabled(enabled: bool, app: tauri::AppHandle) -> Result<bool, String> {
    #[cfg(target_os = "macos")]
    {
        use tauri_plugin_autostart::ManagerExt;
        if is_test_instance_env() {
            return Err("测试实例不允许修改系统开机启动项。".into());
        }
        let manager = app.autolaunch();
        let res = if enabled {
            manager.enable()
        } else {
            manager.disable()
        };
        res.map_err(|error| format!("无法更新开机启动状态：{error}"))?;
        return manager
            .is_enabled()
            .map_err(|error| format!("无法校验开机启动状态：{error}"));
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (enabled, app);
        Err("当前平台暂不支持开机启动设置。".into())
    }
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct ModelSettings {
    provider: String,
    model: String,
    base_url: String,
    has_api_key: bool,
    fast_provider: String,
    fast_model: String,
    fast_base_url: String,
}

fn config_value<'a>(contents: &'a str, name: &str) -> Option<&'a str> {
    contents.lines().filter_map(|line| line.split_once('=')).find_map(|(key, value)| {
        (key.trim() == name).then_some(value.trim())
    })
}

fn read_model_settings_file(path: &std::path::Path) -> Result<ModelSettings, String> {
    let contents = fs::read_to_string(path).map_err(|error| format!("无法读取模型配置：{error}"))?;
    Ok(ModelSettings {
        provider: config_value(&contents, "LLM_PROVIDER").unwrap_or("deepseek").into(),
        model: config_value(&contents, "LLM_MODEL").unwrap_or("deepseek-chat").into(),
        base_url: config_value(&contents, "LLM_BASE_URL").unwrap_or("").into(),
        has_api_key: config_value(&contents, "LLM_API_KEY").is_some_and(|value| !value.is_empty()),
        fast_provider: config_value(&contents, "FAST_MODEL_PROVIDER").unwrap_or("").into(),
        fast_model: config_value(&contents, "FAST_MODEL_NAME").unwrap_or("").into(),
        fast_base_url: config_value(&contents, "FAST_MODEL_BASE_URL").unwrap_or("").into(),
    })
}

fn validate_optional_base_url(base_url: &str) -> Result<(), String> {
    if base_url.is_empty() {
        return Ok(());
    }
    let url = url::Url::parse(base_url).map_err(|_| "请输入有效的 Base URL。")?;
    let local_http = url.scheme() == "http" && matches!(url.host_str(), Some("localhost" | "127.0.0.1"));
    if !(url.scheme() == "https" || local_http) || url.host_str().is_none()
        || !url.username().is_empty() || url.password().is_some()
        || url.query().is_some() || url.fragment().is_some()
    {
        return Err("Base URL 须使用 HTTPS；本机 localhost 可用 HTTP，且不能含账号、参数或片段。".into());
    }
    Ok(())
}

// 始终先写同目录私有临时文件，再替换旧配置；写入中断不能留下半份 .env。
fn write_private_config(path: &std::path::Path, contents: &str) -> Result<(), String> {
    let mut random = [0_u8; 8];
    getrandom::fill(&mut random).map_err(|error| format!("无法准备配置写入：{error}"))?;
    let suffix = random.iter().map(|byte| format!("{byte:02x}")).collect::<String>();
    let temporary = path.with_extension(format!("env.{suffix}.tmp"));
    let result = (|| -> std::io::Result<()> {
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut file = options.open(&temporary)?;
        file.write_all(contents.as_bytes())?;
        file.sync_all()?;
        fs::rename(&temporary, path)?;
        if let Some(parent) = path.parent() {
            let _ = File::open(parent).and_then(|directory| directory.sync_all());
        }
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&temporary);
    }
    result.map_err(|error| format!("无法保存模型配置：{error}"))
}

fn save_model_settings_file(
    path: &std::path::Path, provider: &str, model: &str, base_url: &str, api_key: &str,
) -> Result<ModelSettings, String> {
    let provider = provider.trim();
    let model = model.trim();
    let base_url = base_url.trim();
    let api_key = api_key.trim();
    if !matches!(provider, "openai" | "deepseek" | "stepfun" | "mimo") {
        return Err("当前桌面设置只支持 openai、deepseek、stepfun 和 mimo 供应商。".into());
    }
    if model.is_empty() || model.len() > 128 || model.chars().any(char::is_control) {
        return Err("模型名不能为空、超过 128 字符或包含控制字符。".into());
    }
    validate_optional_base_url(base_url)?;
    if api_key.len() > 4096 || api_key.chars().any(|character| character.is_whitespace() || character.is_control()) {
        return Err("API Key 不能包含空白或控制字符，也不能超过 4096 字符。".into());
    }
    let contents = fs::read_to_string(path).map_err(|error| format!("无法读取模型配置：{error}"))?;
    let old = read_model_settings_file(path)?;
    if api_key.is_empty() && (!old.has_api_key || old.provider != provider || old.base_url != base_url) {
        return Err("首次配置或切换供应商、Base URL 时，请输入对应的 API Key。".into());
    }
    let saved_key = if api_key.is_empty() {
        config_value(&contents, "LLM_API_KEY").unwrap_or("")
    } else {
        api_key
    };
    let mut updated = contents.lines().filter(|line| {
        *line != "# AXU_MODEL_SETTINGS_V1" && !matches!(line.split_once('=').map(|(key, _)| key.trim()),
            Some("LLM_PROVIDER" | "LLM_MODEL" | "LLM_BASE_URL" | "LLM_API_KEY"))
    }).collect::<Vec<_>>().join("\n");
    if !updated.is_empty() {
        updated.push('\n');
    }
    updated.push_str(&format!(
        "# AXU_MODEL_SETTINGS_V1\nLLM_PROVIDER={provider}\nLLM_MODEL={model}\nLLM_BASE_URL={base_url}\nLLM_API_KEY={saved_key}\n"
    ));
    write_private_config(path, &updated)?;
    read_model_settings_file(path)
}

fn save_fast_model_settings_file(
    path: &std::path::Path, fast_provider: &str, fast_model: &str, fast_base_url: &str,
) -> Result<ModelSettings, String> {
    let fast_provider = fast_provider.trim();
    let fast_model = fast_model.trim();
    let fast_base_url = fast_base_url.trim();
    if !fast_provider.is_empty() && !matches!(fast_provider, "openai" | "deepseek" | "stepfun" | "mimo") {
        return Err("快模型供应商只支持继承主模型或 openai、deepseek、stepfun、mimo。".into());
    }
    if fast_model.len() > 128 || fast_model.chars().any(char::is_control) {
        return Err("快模型名不能超过 128 字符或包含控制字符。".into());
    }
    validate_optional_base_url(fast_base_url)?;
    let contents = fs::read_to_string(path).map_err(|error| format!("无法读取模型配置：{error}"))?;
    let mut updated = contents.lines().filter(|line| {
        !matches!(line.split_once('=').map(|(key, _)| key.trim()),
            Some("FAST_MODEL_PROVIDER" | "FAST_MODEL_NAME" | "FAST_MODEL_BASE_URL"))
    }).collect::<Vec<_>>().join("\n");
    if !updated.is_empty() {
        updated.push('\n');
    }
    if !fast_model.is_empty() {
        updated.push_str(&format!(
            "FAST_MODEL_PROVIDER={fast_provider}\nFAST_MODEL_NAME={fast_model}\nFAST_MODEL_BASE_URL={fast_base_url}\n"
        ));
    }
    write_private_config(path, &updated)?;
    read_model_settings_file(path)
}

const KEYCHAIN_SERVICE: &str = "com.fmq.automationagent";

#[cfg(target_os = "macos")]
fn keychain_find(account: &str) -> Option<String> {
    let output = std::process::Command::new("/usr/bin/security")
        .args(["find-generic-password", "-a", account, "-s", KEYCHAIN_SERVICE, "-w"])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let secret = String::from_utf8_lossy(&output.stdout).trim_end_matches(['\r', '\n']).to_string();
    (!secret.is_empty()).then_some(secret)
}

#[cfg(not(target_os = "macos"))]
fn keychain_find(_account: &str) -> Option<String> {
    None
}

#[cfg(target_os = "macos")]
fn keychain_set(account: &str, value: &str) -> Result<(), String> {
    let escaped_acc = account.replace('\\', "\\\\").replace('"', "\\\"");
    let escaped_svc = KEYCHAIN_SERVICE.replace('\\', "\\\\").replace('"', "\\\"");
    let escaped_val = value.replace('\\', "\\\\").replace('"', "\\\"");
    let script = format!(
        "add-generic-password -U -a \"{escaped_acc}\" -s \"{escaped_svc}\" -w \"{escaped_val}\"\n"
    );
    let mut child = std::process::Command::new("/usr/bin/security")
        .arg("-i")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("无法调用 macOS Keychain：{error}"))?;
    if let Some(mut stdin) = child.stdin.take() {
        stdin
            .write_all(script.as_bytes())
            .map_err(|error| format!("写入 Keychain 失败：{error}"))?;
    }
    let output = child
        .wait_with_output()
        .map_err(|error| format!("等待 Keychain 响应失败：{error}"))?;
    if !output.status.success() {
        return Err("保存 API Key 到 macOS Keychain 失败。".into());
    }
    Ok(())
}

#[cfg(not(target_os = "macos"))]
fn keychain_set(_account: &str, _value: &str) -> Result<(), String> {
    Err("当前平台不支持 macOS Keychain。".into())
}

#[tauri::command]
fn get_model_settings(state: State<'_, Arc<RuntimeState>>) -> Result<ModelSettings, String> {
    let mut settings = read_model_settings_file(&PathBuf::from(&state.info().config_path))?;
    if !settings.has_api_key && keychain_find("LLM_API_KEY").is_some() {
        settings.has_api_key = true;
    }
    Ok(settings)
}

#[tauri::command]
fn save_model_settings(
    provider: String, model: String, base_url: String, api_key: String,
    fast_provider: Option<String>, fast_model: Option<String>, fast_base_url: Option<String>,
    state: State<'_, Arc<RuntimeState>>,
) -> Result<ModelSettings, String> {
    let config_path = PathBuf::from(&state.info().config_path);
    let trimmed_key = api_key.trim();
    if cfg!(target_os = "macos") {
        let settings = read_model_settings_file(&config_path)?;
        let keychain_has_key = keychain_find("LLM_API_KEY").is_some();
        if trimmed_key.is_empty() && !settings.has_api_key && !keychain_has_key {
            return Err("首次配置模型时，请输入对应的 API Key。".into());
        }
        if !trimmed_key.is_empty() {
            if trimmed_key.len() > 4096 || trimmed_key.chars().any(|c| c.is_whitespace() || c.is_control()) {
                return Err("API Key 不能包含空白或控制字符，也不能超过 4096 字符。".into());
            }
            keychain_set("LLM_API_KEY", trimmed_key)?;
        } else if settings.has_api_key {
            if let Ok(contents) = fs::read_to_string(&config_path) {
                if let Some(legacy_key) = config_value(&contents, "LLM_API_KEY").filter(|v| !v.is_empty()) {
                    let _ = keychain_set("LLM_API_KEY", legacy_key);
                }
            }
        }
        let placeholder = if trimmed_key.is_empty() && !keychain_has_key && !settings.has_api_key { "" } else { "keychain_managed" };
        let mut updated = save_model_settings_file(&config_path, &provider, &model, &base_url, placeholder)?;
        if let Some(fm) = fast_model.as_deref() {
            updated = save_fast_model_settings_file(
                &config_path,
                fast_provider.as_deref().unwrap_or(""),
                fm,
                fast_base_url.as_deref().unwrap_or(""),
            )?;
        }
        if let Ok(contents) = fs::read_to_string(&config_path) {
            let cleaned = contents.replace("LLM_API_KEY=keychain_managed\n", "LLM_API_KEY=\n");
            let _ = write_private_config(&config_path, &cleaned);
        }
        updated.has_api_key = true;
        return Ok(updated);
    }
    let mut updated = save_model_settings_file(&config_path, &provider, &model, &base_url, &api_key)?;
    if let Some(fm) = fast_model.as_deref() {
        updated = save_fast_model_settings_file(
            &config_path,
            fast_provider.as_deref().unwrap_or(""),
            fm,
            fast_base_url.as_deref().unwrap_or(""),
        )?;
    }
    Ok(updated)
}

fn migrate_legacy_model_defaults(config_path: &PathBuf) -> Result<(), String> {
    let contents = fs::read_to_string(config_path)
        .map_err(|error| format!("无法读取桌面配置文件：{error}"))?;
    // 设置页已明确保存的 DeepSeek 默认值属于用户选择，不能再迁移成 MiniMax。
    if contents.lines().any(|line| line == "# AXU_MODEL_SETTINGS_V1") {
        return Ok(());
    }
    if config_value(&contents, "LLM_PROVIDER") != Some("deepseek")
        || config_value(&contents, "LLM_MODEL") != Some("deepseek-chat")
        || config_value(&contents, "LLM_BASE_URL").is_some_and(|base_url| !base_url.is_empty())
    {
        return Ok(());
    }

    let mut updated = String::new();
    let mut provider_found = false;
    let mut model_found = false;
    let mut base_url_found = false;
    for line in contents.lines() {
        match line.split_once('=').map(|(name, _)| name.trim()) {
            Some("LLM_PROVIDER") => {
                updated.push_str("LLM_PROVIDER=openai\n");
                provider_found = true;
            }
            Some("LLM_MODEL") => {
                updated.push_str("LLM_MODEL=MiniMax-M3\n");
                model_found = true;
            }
            Some("LLM_BASE_URL") => {
                updated.push_str("LLM_BASE_URL=https://api.minimaxi.com/v1\n");
                base_url_found = true;
            }
            _ => {
                updated.push_str(line);
                updated.push('\n');
            }
        }
    }
    if !provider_found {
        updated.push_str("LLM_PROVIDER=openai\n");
    }
    if !model_found {
        updated.push_str("LLM_MODEL=MiniMax-M3\n");
    }
    if !base_url_found {
        updated.push_str("LLM_BASE_URL=https://api.minimaxi.com/v1\n");
    }
    write_private_config(config_path, &updated)
}

fn create_runtime_state(app: &tauri::AppHandle) -> Result<Arc<RuntimeState>, String> {
    let default_app_home = app
        .path()
        .app_data_dir()
        .map_err(|error| format!("无法确定应用支持目录：{error}"))?;
    let app_home = resolve_app_home_from_override(
        std::env::var("AXU_TEST_APP_HOME").ok(),
        default_app_home,
    );
    let logs_dir = app_home.join("logs");
    fs::create_dir_all(&logs_dir)
        .map_err(|error| format!("无法创建应用数据目录：{error}"))?;

    let default_working_directory = app_home.join("data");
    fs::create_dir_all(&default_working_directory)
        .map_err(|error| format!("无法创建默认工作目录：{error}"))?;
    let working_directory_path = app_home.join("working-directory.txt");
    let (working_directory, working_directories) =
        read_working_directories(&working_directory_path, &default_working_directory)?;
    // 首次启动时也持久化默认目录；常驻 sidecar 会用这份宿主清单校验每轮工作区。
    persist_working_directories(&working_directory_path, &working_directories)?;

    let config_path = app_home.join(".env");
    if !config_path.exists() {
        write_private_config(
            &config_path,
            "# 阿序 · Axu 桌面运行时配置。修改后重启应用生效。\n\
             LLM_PROVIDER=openai\n\
             LLM_MODEL=MiniMax-M3\n\
             LLM_BASE_URL=https://api.minimaxi.com/v1\n\
             LLM_TEMPERATURE=0.3\n\
             LLM_API_KEY=\n",
        )?;
    }
    migrate_legacy_model_defaults(&config_path)?;

    let log_path = logs_dir.join("runtime.log");
    let log_file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .map_err(|error| format!("无法打开运行日志：{error}"))?;

    Ok(Arc::new(RuntimeState {
        info: Mutex::new(RuntimeInfo {
            service_url: String::new(),
            access_token: String::new(),
            readiness: String::new(),
            config_path: config_path.to_string_lossy().into_owned(),
            log_path: log_path.to_string_lossy().into_owned(),
            working_directory,
            working_directories,
            status: "starting".into(),
            error: None,
            host_pid: std::process::id(),
            sidecar_pid: None,
            app_home: app_home.clone(),
            is_test_instance: is_test_instance_env(),
        }),
        child: Mutex::new(None),
        log_file: Mutex::new(log_file),
        app_home: app_home.clone(),
        started_at: Mutex::new(Instant::now()),
        exited: AtomicBool::new(false),
        stopping: AtomicBool::new(false),
        background_scheduler_enabled: AtomicBool::new(
            effective_scheduler_enabled(
                read_desktop_settings_file(&app_home).background_scheduler_enabled,
                is_test_instance_env(),
            ),
        ),
    }))
}

fn generate_startup_credentials() -> Result<(String, String), String> {
    // 每次启动轮换凭证。健康检查验证独立标记，不向探测端口发送访问凭证。
    let mut startup_random = [0_u8; 64];
    getrandom::fill(&mut startup_random)
        .map_err(|error| format!("无法生成桌面服务凭证：{error}"))?;
    let encode = |bytes: &[u8]| -> String {
        bytes.iter().map(|byte| format!("{byte:02x}")).collect()
    };
    Ok((encode(&startup_random[..32]), encode(&startup_random[32..])))
}

fn health_response_matches(status_line: &str, body: &str, readiness: &str) -> bool {
    status_line.starts_with("HTTP/1.1 200 ")
        && body.contains("\"status\":\"ok\"")
        && body.contains(&format!("\"readiness\":\"{readiness}\""))
}

fn start_runtime(app: &tauri::AppHandle, state: &Arc<RuntimeState>) -> Result<(), String> {
    let (access_token, readiness) = generate_startup_credentials()?;

    let port = TcpListener::bind(("127.0.0.1", 0))
        .and_then(|listener| listener.local_addr())
        .map_err(|error| format!("无法分配本机服务端口：{error}"))?
        .port();
    let service_url = format!("http://127.0.0.1:{port}");
    let port_arg = port.to_string();
    let working_directory = state
        .info
        .lock()
        .map_err(|_| "无法读取 Agent 工作目录。".to_string())?
        .working_directory
        .clone();

    let allow_schedule = state.background_scheduler_enabled.load(Ordering::Acquire);
    let mut args = vec!["--host".to_string(), "127.0.0.1".to_string(), "--port".to_string(), port_arg];
    if !allow_schedule {
        args.push("--no-schedule".to_string());
    }
    let mut command = app
        .shell()
        .sidecar(SIDECAR_NAME)
        .map_err(|error| format!("找不到已打包的 Python sidecar：{error}"))?
        .args(args)
        .env("AUTOMATION_AGENT_HOME", &state.app_home)
        .env("__CLI_DATA_DIR__", &working_directory)
        .env("AUTOMATION_AGENT_SIDECAR_TOKEN", &access_token)
        .env("AUTOMATION_AGENT_SIDECAR_READINESS", &readiness)
        .set_process_group(true)
        .kill_on_drop(true);
    if let Ok(workcopies_dir) = std::env::var("AXU_WORKCOPIES_DIR") {
        let trimmed = workcopies_dir.trim();
        if !trimmed.is_empty() {
            command = command.env("AXU_WORKCOPIES_DIR", trimmed);
        }
    }
    if is_test_instance_env() {
        command = command.env("AUTOMATION_AGENT_TEST_MODE", "1");
    }
    if allow_schedule {
        command = command.env("AUTOMATION_AGENT_DESKTOP_SCHEDULE", "1");
    }
    let (mut receiver, child) = command
        .spawn()
        .map_err(|error| format!("无法启动 Python sidecar：{error}"))?;
    let spawned_pid = child.pid();

    let expected_readiness = readiness.clone();
    {
        let mut info = state.info.lock().expect("runtime info mutex poisoned");
        info.service_url = service_url.clone();
        info.access_token = access_token;
        info.readiness = readiness;
        info.status = "starting".into();
        info.error = None;
        info.sidecar_pid = Some(spawned_pid);
    }
    *state.started_at.lock().expect("runtime start time mutex poisoned") = Instant::now();
    state.exited.store(false, Ordering::Release);
    state.stopping.store(false, Ordering::Release);
    *state.child.lock().expect("runtime child mutex poisoned") = Some(child);
    state.log(&format!("启动 Agent 服务：{service_url}"));

    let state_for_events = Arc::clone(state);
    tauri::async_runtime::spawn(async move {
        while let Some(event) = receiver.recv().await {
            match event {
                CommandEvent::Stdout(bytes) | CommandEvent::Stderr(bytes) => {
                    state_for_events.log_output(&bytes);
                }
                CommandEvent::Error(error) => {
                    state_for_events.log(&format!("sidecar 通道错误：{error}"));
                }
                CommandEvent::Terminated(payload) => {
                    let mut info = state_for_events
                        .info
                        .lock()
                        .expect("runtime info mutex poisoned");
                    if info.readiness != expected_readiness {
                        state_for_events.log(&format!(
                            "忽略旧 Python sidecar 退出事件：code={:?}, signal={:?}",
                            payload.code, payload.signal
                        ));
                        continue;
                    }
                    state_for_events.exited.store(true, Ordering::Release);
                    if state_for_events.stopping.load(Ordering::Acquire) {
                        info.status = "stopped".into();
                        info.error = None;
                    } else {
                        info.status = "failed".into();
                        info.error = Some(format!(
                            "Python 服务已退出（code={:?}, signal={:?}）。",
                            payload.code, payload.signal
                        ));
                    }
                    state_for_events.log(&format!(
                        "Python sidecar 退出：code={:?}, signal={:?}",
                        payload.code, payload.signal
                    ));
                }
                _ => {}
            }
        }
    });

    Ok(())
}

fn health_check(service_url: &str, readiness: &str) -> bool {
    let Some(port) = service_url
        .strip_prefix("http://127.0.0.1:")
        .and_then(|value| value.parse::<u16>().ok())
    else {
        return false;
    };
    let address = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&address, Duration::from_millis(250)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
    let request = format!("GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut response = BufReader::new(stream);
    let mut status_line = String::new();
    if response.read_line(&mut status_line).is_err()
        || !status_line.starts_with("HTTP/1.1 200 ")
    {
        return false;
    }

    let mut content_length = None;
    loop {
        let mut header = String::new();
        if response.read_line(&mut header).is_err() || header.is_empty() {
            return false;
        }
        if header == "\r\n" {
            break;
        }
        if let Some((name, value)) = header.split_once(':') {
            if name.eq_ignore_ascii_case("content-length") {
                content_length = value.trim().parse::<usize>().ok();
            }
        }
    }

    let Some(content_length) = content_length.filter(|length| *length <= 4096) else {
        return false;
    };
    let mut body = vec![0; content_length];
    if response.read_exact(&mut body).is_err() {
        return false;
    }
    let body = String::from_utf8_lossy(&body);
    health_response_matches(&status_line, &body, readiness)
}

fn stop_runtime(state: &RuntimeState) {
    let child = state.child.lock().ok().and_then(|mut child| child.take());
    let Some(child) = child else {
        return;
    };

    let runtime = state.info();
    let service_running = health_check(&runtime.service_url, &runtime.readiness);
    if state.exited.load(Ordering::Acquire) && !service_running {
        return;
    }

    state.stopping.store(true, Ordering::Release);
    {
        let mut info = state.info.lock().expect("runtime info mutex poisoned");
        info.status = "stopping".into();
        info.error = None;
    }
    state.log("正在有序停止 Agent 服务。");

    #[cfg(unix)]
    let pid = child.pid() as libc::pid_t;
    #[cfg(not(unix))]
    let pid_num = child.pid();
    // PyInstaller one-file mode can keep the server in a child process, so
    // signal the dedicated process group created for this sidecar.
    #[cfg(unix)]
    unsafe {
        libc::kill(-pid, libc::SIGTERM);
    }
    #[cfg(windows)]
    {
        let _ = std::process::Command::new("taskkill")
            .args(["/PID", &pid_num.to_string(), "/T", "/F"])
            .output();
    }

    let deadline = Instant::now() + Duration::from_secs(3);
    while (!state.exited.load(Ordering::Acquire)
        || health_check(&runtime.service_url, &runtime.readiness))
        && Instant::now() < deadline
    {
        thread::sleep(Duration::from_millis(50));
    }
    if !state.exited.load(Ordering::Acquire)
        || health_check(&runtime.service_url, &runtime.readiness)
    {
        state.log("Agent 服务未在 3 秒内退出，正在终止 sidecar 进程组。");
        #[cfg(unix)]
        unsafe {
            libc::kill(-pid, libc::SIGKILL);
        }
        #[cfg(windows)]
        {
            let _ = std::process::Command::new("taskkill")
                .args(["/PID", &pid_num.to_string(), "/T", "/F"])
                .output();
        }
        let _ = child.kill();
    }
}

/// 发送本地系统通知（macOS 通过 osascript argv 传参，避免脚本注入）。
#[tauri::command]
fn send_system_notification(title: String, body: String) -> Result<(), String> {
    if is_test_instance_env() {
        return Ok(());
    }
    let clean_title: String = title.chars().filter(|c| !c.is_control()).take(120).collect();
    let clean_body: String = body.chars().filter(|c| !c.is_control()).take(300).collect();
    if clean_title.trim().is_empty() && clean_body.trim().is_empty() {
        return Ok(());
    }
    #[cfg(target_os = "macos")]
    {
        let status = std::process::Command::new("/usr/bin/osascript")
            .args([
                "-e",
                "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                "--",
                clean_title.trim(),
                clean_body.trim(),
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map_err(|error| format!("无法发送系统通知：{error}"))?;
        if !status.success() {
            return Err("系统通知命令返回非零状态。".into());
        }
    }
    Ok(())
}

/// 创建并运行 Tauri 应用。
pub fn run() {
    let builder = tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_dialog::init());
    #[cfg(target_os = "macos")]
    let builder = builder.plugin(tauri_plugin_autostart::init(
        tauri_plugin_autostart::MacosLauncher::LaunchAgent,
        Some(vec![]),
    ));
    let app = builder
        .invoke_handler(tauri::generate_handler![
            runtime_info,
            read_runtime_log,
            restart_runtime,
            get_model_settings,
            save_model_settings,
            get_desktop_settings,
            save_desktop_settings,
            get_autostart_enabled,
            set_autostart_enabled,
            set_working_directory,
            remove_working_directory,
            reveal_workspace_file,
            open_external_url,
            send_system_notification
        ])
        .setup(|app| {
            let state = create_runtime_state(app.handle())
                .map_err(std::io::Error::other)?;
            app.manage(Arc::clone(&state));
            let show_item = MenuItem::with_id(app, "show_window", "显示阿序窗口", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit_app", "退出阿序（停止后台服务）", true, None::<&str>)?;
            let tray_menu = Menu::with_items(app, &[&show_item, &quit_item])?;
            let mut tray_builder = TrayIconBuilder::new()
                .menu(&tray_menu)
                .tooltip("阿序 · Axu")
                .on_menu_event(|app, event| match event.id().as_ref() {
                    "show_window" => {
                        if let Some(window) = app.get_webview_window("main") {
                            let _ = window.show();
                            let _ = window.set_focus();
                        }
                    }
                    "quit_app" => {
                        if let Some(state) = app.try_state::<Arc<RuntimeState>>() {
                            stop_runtime(state.inner());
                        }
                        app.exit(0);
                    }
                    _ => {}
                });
            if let Some(icon) = app.default_window_icon() {
                tray_builder = tray_builder.icon(icon.clone());
            }
            tray_builder.build(app)?;
            if let Err(error) = start_runtime(app.handle(), &state) {
                state.fail(error);
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                if let Some(state) = window.try_state::<Arc<RuntimeState>>() {
                    if state.background_scheduler_enabled.load(Ordering::Acquire) {
                        api.prevent_close();
                        let _ = window.hide();
                        state.log("窗口已隐藏至系统托盘，后台定时调度保持运行。");
                    } else {
                        stop_runtime(state.inner());
                    }
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("启动阿序 · Axu 桌面应用失败");

    app.run(|app_handle, event| {
        if matches!(event, tauri::RunEvent::Exit) {
            if let Some(state) = app_handle.try_state::<Arc<RuntimeState>>() {
                stop_runtime(state.inner());
            }
        }
    });
}
