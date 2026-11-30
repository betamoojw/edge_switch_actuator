#   ESP32 SvelteKit --
#
#   A simple, secure and extensible framework for IoT projects for ESP32 platforms
#   with responsive Sveltekit front-end built with TailwindCSS and DaisyUI.
#   https://github.com/theelims/ESP32-sveltekit
#
#   Copyright (C) 2018 - 2023 rjwats
#   Copyright (C) 2023 - 2024 theelims
#   Copyright (C) 2023 Maxtrium B.V. [ code available under dual license ]
#   Copyright (C) 2024 runeharlyk
#   Copyright (C) 2025 hmbacher
#
#   All Rights Reserved. This software may be modified and distributed under
#   the terms of the LGPL v3 license. See the LICENSE file for details.

"""PlatformIO pre-build hook for embedded and LittleFS Web UI resources."""

import subprocess
import sys
from pathlib import Path

from prebuild_utils import is_build_task
from SCons.Script import COMMAND_LINE_TARGETS
from web_ui import prepare_web_ui

Import("env")  # noqa: F821 - SCons injects the import function and environment.
env = globals()["env"]


def has_embed_flag(flags):
    return any(
        (define[0] if isinstance(define, (list, tuple)) else define) == "EMBED_WWW"
        for define in env.ParseFlags(flags).get("CPPDEFINES", [])
    )


if is_build_task(["build", "upload", "buildfs", "erase_upload"]):
    project = Path(env["PROJECT_DIR"])
    embed = has_embed_flag(env["BUILD_FLAGS"]) and not has_embed_flag(env.get("BUILD_UNFLAGS", []))
    env["WEB_UI_PROOF"] = prepare_web_ui(project, embed)
    if not embed and "upload" in COMMAND_LINE_TARGETS and "uploadfs" not in COMMAND_LINE_TARGETS:
        print("Build LittleFS file system image and upload to ESP32")
        subprocess.run(
            [sys.executable, "-m", "platformio", "run", "-e", env["PIOENV"], "-t", "uploadfs"],
            cwd=project, check=True,
        )
