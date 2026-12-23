mod api;
mod frontend;
mod state;
mod window;

use pyo3::prelude::*;

#[pymodule]
fn appkit(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(api::show, m)?)?;
    m.add_function(wrap_pyfunction!(api::poll, m)?)?;
    m.add_function(wrap_pyfunction!(api::log, m)?)?;
    m.add_function(wrap_pyfunction!(api::progress, m)?)?;
    m.add_function(wrap_pyfunction!(api::status, m)?)?;
    m.add_function(wrap_pyfunction!(api::update, m)?)?;
    m.add_function(wrap_pyfunction!(api::close, m)?)?;
    m.add_function(wrap_pyfunction!(api::version, m)?)?;
    Ok(())
}