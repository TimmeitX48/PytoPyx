export const base = (path) => String(path || "").split(/[\\/]/).filter(Boolean).pop() || "";
export const stem = (path) => base(path).replace(/\.[^.]+$/, "");

const isFile = (path) => /\.[^.\\/]+$/.test(base(path));

export function programName(cfg) {
  return (cfg.exe_name || "").trim().replace(/\.exe$/i, "") || stem(cfg.main) || "program";
}

export function target(cfg) {
  if (cfg.mode === "pyd") return stem(cfg.main) + ".pyd";
  if (cfg.mode === "pyx") return stem(cfg.main) + ".pyx";
  if (cfg.mode === "setup") return programName(cfg) + "-setup.exe";
  return programName(cfg) + ".exe";
}

// What the build leaves on disk: [name, note] rows.
export function outputFiles(cfg, env, t) {
  if (cfg.mode === "pyd" || cfg.mode === "pyx") return [[target(cfg), ""]];
  const rows = [];
  if (cfg.mode === "setup") rows.push([target(cfg), t("file_installer")]);
  rows.push([programName(cfg) + ".exe", t("file_app")]);
  for (const path of cfg.data || []) {
    if ((env.code || []).includes(path)) continue; // compiled into the exe
    if (isFile(path)) rows.push([base(path), ""]);
    else if (cfg.pack_assets) rows.push([`_resources\\${base(path)}\\${base(path)}.pak`, t("file_encrypted")]);
    else rows.push([base(path) + "\\", ""]);
  }
  rows.push(["_libs\\", t("file_libs")]);
  const python = `python${env.python}`;
  rows.push([`${python}.dll`, t("file_python")]);
  if (!cfg.system_python) rows.push([`${python}.zip`, t("file_stdlib")]);
  return rows;
}
