use std::fs;
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::{Deserialize, Serialize};

const DEFAULT_APP_PORT: u16 = 8765;
const DEFAULT_PG_PORT: u16 = 55432;
const PORT_SCAN: u16 = 50;

/// 桌面端有两个互不干扰的空间：
/// - `Local`：内置 PostgreSQL，数据只在本机，离线可用；
/// - `Server`：直接打开局域网/远端服务器站点，身份与数据都在服务器上。
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Space {
    Local,
    Server,
}

impl Space {
    pub fn as_str(self) -> &'static str {
        match self {
            Space::Local => "local",
            Space::Server => "server",
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct DesktopConfig {
    pub app_port: u16,
    pub pg_port: u16,
    #[serde(default)]
    pub lan_enabled: bool,
    #[serde(default)]
    pub selected_lan_ip: Option<String>,
    /// `None` 表示还没有选过空间，首次启动时展示选择页。
    /// 字段缺失（0.9.0 及更早的配置）按 `Local` 处理，避免老用户被弹选择页；
    /// 显式写成 `null` 则保持未选择，重启后仍会显示选择页。
    #[serde(default = "legacy_space_default")]
    pub space: Option<Space>,
    #[serde(default)]
    pub server_url: Option<String>,
}

fn legacy_space_default() -> Option<Space> {
    Some(Space::Local)
}

impl Default for DesktopConfig {
    fn default() -> Self {
        Self {
            app_port: DEFAULT_APP_PORT,
            pg_port: DEFAULT_PG_PORT,
            lan_enabled: false,
            selected_lan_ip: None,
            space: None,
            server_url: None,
        }
    }
}

/// 校验并规范化服务器地址；只接受 http/https，不允许携带账号密码。
pub fn normalize_server_url(raw: &str) -> Result<String, String> {
    let value = raw.trim().trim_end_matches('/').to_string();
    if value.is_empty() {
        return Err("请填写服务器地址，例如 http://10.47.242.126:8000".to_string());
    }
    if value.len() > 300 {
        return Err("地址太长，请检查是否粘贴了多余内容".to_string());
    }
    let lower = value.to_ascii_lowercase();
    if !(lower.starts_with("http://") || lower.starts_with("https://")) {
        return Err("地址需要以 http:// 或 https:// 开头".to_string());
    }
    if value.chars().any(char::is_whitespace) {
        return Err("地址中不能包含空格".to_string());
    }
    let rest = &value[value.find("://").map(|index| index + 3).unwrap_or(0)..];
    if rest.is_empty() || rest.starts_with('/') {
        return Err("地址缺少主机名，例如 http://10.47.242.126:8000".to_string());
    }
    if rest.contains('@') {
        return Err("请不要在地址里写账号或密码".to_string());
    }
    Ok(value)
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RuntimeState {
    pub sidecar_pid: u32,
    pub sidecar_exe: String,
    pub pg_port: u16,
}

fn port_free(port: u16) -> bool {
    TcpListener::bind(("127.0.0.1", port)).is_ok()
}

fn find_free(start: u16) -> Result<u16, String> {
    (start..start.saturating_add(PORT_SCAN))
        .find(|port| port_free(*port))
        .ok_or_else(|| format!("从 {start} 起没有空闲端口，请关闭占用端口的程序后重试"))
}

fn valid_port(port: u16) -> bool {
    port >= 1024
}

pub fn config_path(home: &Path) -> PathBuf {
    home.join("config.json")
}

pub fn load_or_create(home: &Path) -> Result<DesktopConfig, String> {
    let path = config_path(home);
    if path.exists() {
        let text = fs::read_to_string(&path)
            .map_err(|err| format!("无法读取 {}：{err}", path.display()))?;
        let mut config: DesktopConfig = serde_json::from_str(&text)
            .map_err(|err| format!("配置文件损坏：{}（{err}）", path.display()))?;
        if !valid_port(config.app_port) || !valid_port(config.pg_port) {
            return Err(format!("配置端口无效：{}", path.display()));
        }
        if let Some(url) = config.server_url.as_deref() {
            match normalize_server_url(url) {
                Ok(url) => config.server_url = Some(url),
                Err(_) => config.server_url = None,
            }
        }
        return Ok(config);
    }

    let config = DesktopConfig {
        app_port: find_free(DEFAULT_APP_PORT)?,
        pg_port: find_free(DEFAULT_PG_PORT)?,
        ..Default::default()
    };
    save(home, &config)?;
    Ok(config)
}

pub fn save(home: &Path, config: &DesktopConfig) -> Result<(), String> {
    let path = config_path(home);
    let body =
        serde_json::to_string_pretty(config).map_err(|err| format!("无法序列化配置：{err}"))?;
    fs::write(&path, body + "\n").map_err(|err| format!("无法写入 {}：{err}", path.display()))
}

fn state_path(home: &Path) -> PathBuf {
    home.join("run").join("state.json")
}

pub fn write_state(home: &Path, state: &RuntimeState) -> Result<(), String> {
    let path = state_path(home);
    let body =
        serde_json::to_string_pretty(state).map_err(|err| format!("无法序列化运行状态：{err}"))?;
    fs::write(&path, body + "\n").map_err(|err| format!("无法写入 {}：{err}", path.display()))
}

pub fn clear_state(home: &Path) {
    let _ = fs::remove_file(state_path(home));
}

fn same_exe(left: &Path, right: &Path) -> bool {
    let left = left.canonicalize().unwrap_or_else(|_| left.to_path_buf());
    let right = right.canonicalize().unwrap_or_else(|_| right.to_path_buf());
    if cfg!(windows) {
        left.to_string_lossy()
            .eq_ignore_ascii_case(&right.to_string_lossy())
    } else {
        left == right
    }
}

/// 只结束上次异常退出留下的、exe 路径匹配的 sidecar；随后删除状态文件。
pub fn cleanup_stale(home: &Path) {
    let path = state_path(home);
    let Ok(text) = fs::read_to_string(&path) else {
        return;
    };
    let Ok(state) = serde_json::from_str::<RuntimeState>(&text) else {
        let _ = fs::remove_file(&path);
        return;
    };

    use sysinfo::{Pid, ProcessesToUpdate, System};
    let mut system = System::new_all();
    system.refresh_processes(ProcessesToUpdate::All, true);
    if let Some(process) = system.process(Pid::from_u32(state.sidecar_pid)) {
        let expected = PathBuf::from(&state.sidecar_exe);
        match process.exe() {
            Some(exe) if same_exe(exe, &expected) => {
                process.kill();
                std::thread::sleep(Duration::from_millis(800));
            }
            _ => {}
        }
    }
    let _ = fs::remove_file(&path);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn temp_home(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|value| value.as_nanos())
            .unwrap_or(0);
        let home = std::env::temp_dir().join(format!("ls-config-test-{tag}-{nanos}"));
        fs::create_dir_all(&home).expect("create temp home");
        home
    }

    #[test]
    fn server_url_normalizes_lan_address() {
        assert_eq!(
            normalize_server_url(" http://10.47.242.126:8000/ ").unwrap(),
            "http://10.47.242.126:8000"
        );
        assert_eq!(
            normalize_server_url("https://example.edu/ls").unwrap(),
            "https://example.edu/ls"
        );
    }

    #[test]
    fn server_url_rejects_non_http_schemes() {
        for value in [
            "",
            "10.47.242.126:8000",
            "ftp://example.edu",
            "file:///tmp/x",
        ] {
            assert!(
                normalize_server_url(value).is_err(),
                "{value} should be rejected"
            );
        }
    }

    #[test]
    fn server_url_rejects_credentials_and_spaces() {
        assert!(normalize_server_url("http://user:pass@example.edu").is_err());
        assert!(normalize_server_url("http://example.edu /ls").is_err());
    }

    #[test]
    fn legacy_config_without_space_uses_local() {
        let home = temp_home("legacy");
        let path = config_path(&home);
        fs::write(
            &path,
            r#"{"app_port":8765,"pg_port":55432,"lan_enabled":false,"selected_lan_ip":null}"#,
        )
        .expect("write legacy config");
        let config = load_or_create(&home).expect("load legacy config");
        assert_eq!(config.space, Some(Space::Local));
        let _ = fs::remove_dir_all(home);
    }

    #[test]
    fn explicit_null_space_stays_unset() {
        let home = temp_home("unset");
        let path = config_path(&home);
        fs::write(
            &path,
            r#"{"app_port":8765,"pg_port":55432,"space":null,"server_url":null}"#,
        )
        .expect("write config");
        let config = load_or_create(&home).expect("load config");
        assert_eq!(config.space, None);
        let _ = fs::remove_dir_all(home);
    }

    #[test]
    fn invalid_stored_server_url_is_cleared() {
        let home = temp_home("invalid-url");
        let path = config_path(&home);
        fs::write(
            &path,
            r#"{"app_port":8765,"pg_port":55432,"space":"server","server_url":"file:///etc/passwd"}"#,
        )
        .expect("write config");
        let config = load_or_create(&home).expect("load config");
        assert_eq!(config.space, Some(Space::Server));
        assert_eq!(config.server_url, None);
        let _ = fs::remove_dir_all(home);
    }
}
