// Wrap the same resolver used by Python skills. The project root travels in
// the per-session environment independently of an HTML output directory.
const { spawnSync } = require("node:child_process");

function projectFontCss(text, options = {}) {
  const helper = process.env.BOX_AGENT_PROJECT_FONTS;
  const python = process.env.BOX_AGENT_PYTHON;
  if (!python || !helper) return "";
  const args = [helper, "--css", "--stdin"];
  if (options.role) args.push("--role", options.role);
  if (options.family) args.push("--family", options.family);
  if (options.singleFace) args.push("--single-face");
  const result = spawnSync(python, args, {
    input: text, encoding: "utf8", windowsHide: true, timeout: 20000, maxBuffer: 64 * 1024 * 1024,
  });
  if (result.error || result.status !== 0) {
    console.warn("Could not use local project fonts:", result.error?.message || result.stderr?.trim());
    return "";
  }
  return result.stdout.trim();
}

module.exports = { projectFontCss };
