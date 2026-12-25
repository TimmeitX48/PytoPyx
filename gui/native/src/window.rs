use tao::dpi::LogicalSize;
use tao::event::{Event as TaoEvent, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy};
use tao::platform::run_return::EventLoopExtRunReturn;
use tao::platform::windows::EventLoopBuilderExtWindows;
use tao::window::WindowBuilder;
use wry::{WebContext, WebViewBuilder, WebView};

use crate::frontend;
use crate::state::{self, Event, WindowCmd};

const TITLE: &str = concat!("PytoPyx ", env!("CARGO_PKG_VERSION"));
const WIDTH: f64 = 1080.0;
const HEIGHT: f64 = 720.0;
const MIN_WIDTH: f64 = 820.0;
const MIN_HEIGHT: f64 = 560.0;

fn run_browse(key: &str, title: &str) {
    let dialog = rfd::FileDialog::new().set_title(title);
    let picked = match key {
        "sources" => dialog.add_filter("Python", &["py"]).pick_files(),
        "data_files" => dialog.pick_files(),
        "main" => dialog.add_filter("Python", &["py", "pyw"]).pick_file().map(|p| vec![p]),
        "compiler" => dialog.add_filter("gcc.exe, cl.exe", &["exe"]).pick_file().map(|p| vec![p]),
        "setup_iss" => dialog.add_filter("Inno Setup", &["iss"]).pick_file().map(|p| vec![p]),
        "data_dir" | "sources_dir" | "out" => dialog.pick_folder().map(|p| vec![p]),
        _ => None,
    };
    let paths: Vec<String> = picked
        .unwrap_or_default()
        .into_iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect();
    if paths.is_empty() {
        return;
    }
    let ev = Event {
        kind: "picked".to_string(),
        rest: serde_json::json!({ "key": key, "paths": paths })
            .as_object()
            .cloned()
            .unwrap_or_default(),
    };
    let _ = state::events_tx().send(ev.to_json());
}

fn handle_ipc(payload: &str, proxy: EventLoopProxy<WindowCmd>) {
    let v: serde_json::Value = serde_json::from_str(payload).unwrap_or_default();
    let kind = v.get("type").and_then(|x| x.as_str()).unwrap_or("");
    match kind {
        "ready" => {
            let _ = state::events_tx().send(
                Event {
                    kind: "window_ready".to_string(),
                    rest: Default::default(),
                }
                .to_json(),
            );
            if let Some(cfg) = state::get_cfg() {
                let _ = proxy.send_event(WindowCmd::ReloadCfg(cfg));
            }
        }
        "browse" => {
            let text = |name| v.get(name).and_then(|x| x.as_str()).unwrap_or("");
            run_browse(text("key"), text("title"));
        }
        _ => {
            let _ = state::events_tx().send(payload.to_string());
        }
    }
}

fn bridge(webview: &WebView, cmd: WindowCmd) {
    match cmd {
        WindowCmd::EvalJs(js) => {
            if let Err(e) = webview.evaluate_script(&js) {
                let _ = state::events_tx().send(
                    Event {
                        kind: "js_error".to_string(),
                        rest: serde_json::json!({ "value": e.to_string() }).as_object().cloned().unwrap_or_default(),
                    }
                    .to_json(),
                );
            }
        }
        WindowCmd::ReloadCfg(cfg) => {
            let js = format!("window.__ptp.setCfg({})", cfg);
            let _ = webview.evaluate_script(&js);
        }
        WindowCmd::Close => {}
    }
}

pub fn run(rx: crossbeam_channel::Receiver<WindowCmd>) {
    let result = run_inner(rx);
    if let Some(link) = state::window_link().lock().unwrap().as_ref() {
        link.running.store(false, std::sync::atomic::Ordering::SeqCst);
    }
    if let Err(msg) = result {
        let ev = Event {
            kind: "window_error".to_string(),
            rest: serde_json::json!({ "value": msg }).as_object().cloned().unwrap_or_default(),
        };
        let _ = state::events_tx().send(ev.to_json());
    }
}

fn run_inner(rx: crossbeam_channel::Receiver<WindowCmd>) -> Result<(), String> {
    let mut el_builder = EventLoopBuilder::<WindowCmd>::with_user_event();
    el_builder.with_any_thread(true);
    let mut event_loop = el_builder.build();
    let proxy = event_loop.create_proxy();

    let window = WindowBuilder::new()
        .with_title(TITLE)
        .with_inner_size(LogicalSize::new(WIDTH, HEIGHT))
        .with_min_inner_size(LogicalSize::new(MIN_WIDTH, MIN_HEIGHT))
        .build(&event_loop)
        .map_err(|e| format!("window: {e}"))?;
    if let Some(monitor) = window.primary_monitor() {
        let (screen, size) = (monitor.size(), window.outer_size());
        window.set_outer_position(tao::dpi::PhysicalPosition::new(
            monitor.position().x + (screen.width.saturating_sub(size.width) / 2) as i32,
            monitor.position().y + (screen.height.saturating_sub(size.height) / 2) as i32,
        ));
    }
    // Same as the page background, so nothing flashes while the page loads.
    let background = match window.theme() {
        tao::window::Theme::Dark => (32, 32, 32, 255),
        _ => (243, 243, 243, 255),
    };

    let ipc_proxy = proxy.clone();
    let mut context = WebContext::new(Some(std::path::PathBuf::from(
        std::env::var("LOCALAPPDATA")
            .map(|p| std::path::Path::new(&p).join("PytoPyx").join("webview2"))
            .unwrap_or_else(|_| "PytoPyx_webview2".into()),
    )));
    let webview = WebViewBuilder::new_with_web_context(&mut context)
        .with_background_color(background)
        .with_custom_protocol("ptp".to_string(), move |_id, request| frontend::respond(&request))
        .with_drag_drop_handler(|event| {
            if let wry::DragDropEvent::Drop { paths, .. } = event {
                let paths: Vec<String> =
                    paths.iter().map(|p| p.to_string_lossy().into_owned()).collect();
                let ev = Event {
                    kind: "dropped".to_string(),
                    rest: serde_json::json!({ "paths": paths })
                        .as_object()
                        .cloned()
                        .unwrap_or_default(),
                };
                let _ = state::events_tx().send(ev.to_json());
            }
            true
        })
        .with_ipc_handler(move |request| {
            let payload = request.body().clone();
            handle_ipc(&payload, ipc_proxy.clone());
        })
        .with_url("ptp://localhost")
        .build(&window)
        .map_err(|e| format!("webview build: {e}"))?;

    std::thread::spawn(move || {
        while let Ok(cmd) = rx.recv() {
            if proxy.send_event(cmd).is_err() {
                break;
            }
        }
    });

    // `run` would end the whole process together with the window.
    event_loop.run_return(move |event, _elwt, control_flow| {
        *control_flow = ControlFlow::Wait;
        match event {
            TaoEvent::UserEvent(cmd) => match cmd {
                WindowCmd::Close => {
                    *control_flow = ControlFlow::Exit;
                }
                cmd => bridge(&webview, cmd),
            },
            TaoEvent::WindowEvent { event, .. } => match event {
                WindowEvent::CloseRequested => {
                    let js = "window.__ptp.systemClose()";
                    if webview.evaluate_script(js).is_err() {
                        *control_flow = ControlFlow::Exit;
                    } else {
                        *control_flow = ControlFlow::Wait;
                    }
                }
                _ => {}
            },
            _ => {}
        }
    });

    let _ = state::events_tx().send(
        Event {
            kind: "closed".to_string(),
            rest: Default::default(),
        }
        .to_json(),
    );
    Ok(())
}
