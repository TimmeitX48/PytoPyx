use std::sync::{
    atomic::{AtomicBool, Ordering},
    OnceLock,
};

use crossbeam_channel::Sender;

pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Clone, Debug)]
pub enum WindowCmd {
    EvalJs(String),
    ReloadCfg(String),
    Close,
}

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct Event {
    #[serde(rename = "type")]
    pub kind: String,
    #[serde(flatten)]
    pub rest: serde_json::Map<String, serde_json::Value>,
}

impl Event {
    pub fn to_json(&self) -> String {
        serde_json::to_string(self).unwrap_or_default()
    }
}

pub static EVENTS_TX: OnceLock<Sender<String>> = OnceLock::new();
pub static EVENTS_RX: OnceLock<crossbeam_channel::Receiver<String>> = OnceLock::new();

fn init_events() {
    if EVENTS_RX.get().is_some() {
        return;
    }
    let (tx, rx) = crossbeam_channel::unbounded::<String>();
    let _ = EVENTS_TX.set(tx);
    let _ = EVENTS_RX.set(rx);
}

pub fn events_tx() -> Sender<String> {
    init_events();
    EVENTS_TX.get().expect("events inited").clone()
}

pub fn events_rx() -> &'static crossbeam_channel::Receiver<String> {
    init_events();
    EVENTS_RX.get().expect("events inited")
}

pub struct WindowLink {
    pub tx: Sender<WindowCmd>,
    pub running: AtomicBool,
}

pub static WINDOW: OnceLock<std::sync::Mutex<Option<WindowLink>>> = OnceLock::new();

pub fn window_link() -> &'static std::sync::Mutex<Option<WindowLink>> {
    WINDOW.get_or_init(|| std::sync::Mutex::new(None))
}

pub fn is_running() -> bool {
    window_link()
        .lock()
        .map(|g| g.as_ref().map_or(false, |w| w.running.load(Ordering::SeqCst)))
        .unwrap_or(false)
}

pub fn send_cmd(cmd: WindowCmd) -> bool {
    window_link()
        .lock()
        .ok()
        .and_then(|g| g.as_ref().map(|w| w.tx.send(cmd).is_ok()))
        .unwrap_or(false)
}

pub static CFG: OnceLock<std::sync::Mutex<Option<String>>> = OnceLock::new();

pub fn cfg_mutex() -> &'static std::sync::Mutex<Option<String>> {
    CFG.get_or_init(|| std::sync::Mutex::new(None))
}

pub fn set_cfg(json: String) {
    *cfg_mutex().lock().unwrap() = Some(json);
}

pub fn get_cfg() -> Option<String> {
    cfg_mutex().lock().unwrap().clone()
}