use std::sync::atomic::AtomicBool;

use pyo3::prelude::*;

use crate::state::{self, WindowCmd, WindowLink};

fn safe_js_string(s: &str) -> String {
    serde_json::to_string(s).unwrap_or_else(|_| "\"\"".to_string())
}

#[pyfunction]
pub fn show(cfg: String) -> PyResult<()> {
    state::events_tx();
    state::set_cfg(cfg.clone());

    if state::is_running() {
        let _ = state::send_cmd(WindowCmd::ReloadCfg(cfg));
        return Ok(());
    }

    let (tx, rx) = crossbeam_channel::unbounded::<WindowCmd>();
    *state::window_link().lock().unwrap() = Some(WindowLink {
        tx,
        running: AtomicBool::new(true),
    });

    std::thread::Builder::new()
        .name("pytopyx-window".to_string())
        .spawn(move || crate::window::run(rx))
        .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("spawn: {e}")))?;

    Ok(())
}

#[pyfunction]
pub fn poll(py: Python, timeout_ms: u64) -> PyResult<Option<String>> {
    // Wait without the GIL, or the build thread would hardly ever run.
    let wait = std::time::Duration::from_millis(timeout_ms);
    match py.detach(|| state::events_rx().recv_timeout(wait)) {
        Ok(s) => Ok(Some(s)),
        Err(_) => Ok(None),
    }
}

#[pyfunction]
pub fn log(text: String, level: String) -> PyResult<()> {
    if state::is_running() {
        let js = format!(
            "window.__ptp.line({}, {})",
            safe_js_string(&text),
            safe_js_string(&level)
        );
        let _ = state::send_cmd(WindowCmd::EvalJs(js));
    }
    Ok(())
}

#[pyfunction]
pub fn progress(frac: f64) -> PyResult<()> {
    if state::is_running() {
        let js = format!("window.__ptp.progress({})", frac);
        let _ = state::send_cmd(WindowCmd::EvalJs(js));
    }
    Ok(())
}

#[pyfunction]
pub fn status(text: String) -> PyResult<()> {
    if state::is_running() {
        let js = format!("window.__ptp.status({})", safe_js_string(&text));
        let _ = state::send_cmd(WindowCmd::EvalJs(js));
    }
    Ok(())
}

#[pyfunction]
pub fn update(cfg: String) -> PyResult<()> {
    if state::is_running() {
        let _ = state::send_cmd(WindowCmd::ReloadCfg(cfg));
    }
    Ok(())
}

#[pyfunction]
pub fn close() -> PyResult<()> {
    let _ = state::send_cmd(WindowCmd::Close);
    Ok(())
}

#[pyfunction]
pub fn version() -> PyResult<String> {
    Ok(state::VERSION.to_string())
}