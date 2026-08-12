# Third-party notices

AModeling is an independent local desktop application. It does not include encrypted
prompts, encrypted modules, unknown fonts, private API keys, cloud-service credentials,
or an offline third-party runtime.

The `resources/templates` directory contains plaintext competition class files, covers,
and non-font formatting assets that are authorized for redistribution by the project
owner. Encrypted files and all template-provided TTF, TTC, and OTF files are excluded.

`apps/api/amodeling/skill_library/` contains separately licensed MIT reference
playbooks; its `LICENSE-MIT-ARIS.txt` must remain with that material. The repository
root `LICENSE` applies to first-party AModeling code and MAS Skills only. Third-party
components remain under their own notices and licenses.

This repository does not bundle Python, TeX, Pandoc, Draw.io, Ghostscript, fonts, or
other system tools. Users install them on their target machine as described in README.
Public builds must retain the upstream notices for Electron/Chromium, SDK packages,
and every redistributed template or asset.
