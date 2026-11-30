"""Build and validate the frontend resources consumed by PlatformIO."""

import argparse
import gzip
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

DEPENDENCY_FILES = ("package.json", "package-lock.json", ".npmrc")
CONFIG_FILES = (
    "vite.config.*", "vite-plugin-*", "svelte.config.*", "tsconfig*.json", "jsconfig*.json",
    "postcss.config.*", "tailwind.config.*", ".env", ".env.local", ".env.production",
    ".env.production.local", ".gitignore",
)
PROJECT_INPUTS = (".gitignore", "docs/actuator-modbus-map.md")
BUNDLE = "_app/immutable/bundle.js"


def files_in(directory):
    return sorted(path for path in directory.rglob("*") if path.is_file())


def fingerprint(root, files):
    entries = sorted((path.relative_to(root).as_posix(), sha256(path)) for path in files)
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def input_fingerprints(root):
    interface = root / "interface"
    deps = [interface / name for name in DEPENDENCY_FILES if (interface / name).is_file()]
    deps += files_in(interface / "vendor")
    web_files = deps + [
        path for directory in ("src", "static", "scripts") for path in files_in(interface / directory)
    ]
    web_files += [
        path for pattern in CONFIG_FILES for path in interface.glob(pattern)
        if path.is_file() and ".timestamp-" not in path.name
    ]
    web_files += [root / name for name in PROJECT_INPUTS if (root / name).is_file()]
    return fingerprint(interface, deps), fingerprint(root, web_files)


def read_stamp(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def write_stamp(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        staged.write_text(json.dumps(value), encoding="utf-8")
        staged.replace(path)


def run_npm(interface, *args):
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None:
        raise RuntimeError("npm not found on PATH")
    subprocess.run([npm, *args], cwd=interface, check=True)


def output_digest(path):
    if path.is_file():
        return sha256(path)
    if path.is_dir():
        files = files_in(path)
        if files:
            return fingerprint(path, files)
    return None


def frontend_digest(build):
    entries = (build / "index.html", build / BUNDLE)
    if not all(path.is_file() and path.stat().st_size > 0 for path in entries):
        return None
    return output_digest(build)


def build_frontend(root, state, deps_digest, inputs):
    interface = root / "interface"
    build = interface / "build"
    stamp = state / "build.json"
    bundle = frontend_digest(build)
    if bundle and read_stamp(stamp) == [inputs, bundle]:
        return bundle

    stamp.unlink(missing_ok=True)
    installed = interface / "node_modules" / ".web-ui-install.json"
    if read_stamp(installed) != deps_digest:
        installed.unlink(missing_ok=True)
        run_npm(interface, "ci")
        if input_fingerprints(root)[0] != deps_digest:
            raise RuntimeError("Frontend dependency inputs changed during npm ci; retry the build")
        write_stamp(installed, deps_digest)
    if build.is_dir():
        shutil.rmtree(build)
    elif build.exists():
        build.unlink()
    run_npm(interface, "run", "build")
    bundle = frontend_digest(build)
    if bundle is None:
        raise RuntimeError("Frontend build did not generate nonempty index.html and bundle.js")
    if input_fingerprints(root)[1] != inputs:
        raise RuntimeError("Frontend inputs changed during the build; retry the build")
    write_stamp(stamp, [inputs, bundle])
    return bundle


def gzip_bytes(path):
    compressed = io.BytesIO()
    with gzip.GzipFile(fileobj=compressed, mode="wb", mtime=0) as stream:
        stream.write(path.read_bytes())
    return compressed.getvalue()


def build_progmem(build, output):
    mime_types = mimetypes.MimeTypes()
    with output.open("w", encoding="utf-8", newline="\n") as header:
        header.write("#include <functional>\n#include <Arduino.h>\n")
        routes = []
        for index, path in enumerate(files_in(build)):
            asset = path.relative_to(build).as_posix()
            mime = mime_types.guess_type(asset)[0] or "application/octet-stream"
            variable = f"ESP_SVELTEKIT_DATA_{index}"
            data = gzip_bytes(path)
            header.write(f"// {asset}\nconst uint8_t {variable}[] = {{\n")
            for offset in range(0, len(data), 16):
                header.write("\t" + "".join(f"0x{byte:02X}," for byte in data[offset:offset + 16]) + "\n")
            header.write("};\n\n")
            routes.append(f'\t\t\thandler("/{asset}", "{mime}", {variable}, {len(data)});\n')

        header.write(
            "typedef std::function<void(const String& uri, const String& contentType, "
            "const uint8_t * content, size_t len)> RouteRegistrationHandler;\n\n"
            "class WWWData {\n\tpublic:\n\t\tstatic void registerRoutes(RouteRegistrationHandler handler) {\n"
            + "".join(routes)
            + "\t\t}\n};\n\n"
        )


def build_littlefs(build, output):
    for path in files_in(build):
        asset = output / path.relative_to(build)
        compressed = asset.with_name(asset.name + ".gz")
        compressed.parent.mkdir(parents=True, exist_ok=True)
        compressed.write_bytes(gzip_bytes(path))


def deployment(root, embed):
    if embed:
        return root / "lib/framework/WWWData.h", "embedded.json", build_progmem
    return root / "data/www", "littlefs.json", build_littlefs


def prepare_web_ui(root, embed):
    state = root / ".pio/web-ui"
    deps, inputs = input_fingerprints(root)
    bundle = build_frontend(root, state, deps, inputs)
    # Generator edits invalidate deployment without requiring another npm build.
    generated_from = [bundle, sha256(Path(__file__))]
    output, stamp_name, generate = deployment(root, embed)
    stamp = state / stamp_name
    digest = output_digest(output)
    if not digest or read_stamp(stamp) != [generated_from, digest]:
        stamp.unlink(missing_ok=True)
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output.parent) as temp:
            staged = Path(temp) / output.name
            generate(root / "interface/build", staged)
            digest = output_digest(staged)
            if not digest:
                raise RuntimeError(f"No frontend resources generated for {output}")
            if output.is_dir():
                shutil.rmtree(output)
            elif staged.is_dir() and output.exists():
                output.unlink()
            staged.replace(output)
        write_stamp(stamp, [generated_from, digest])
        print(f"Generated Web UI resources: {output}")
    else:
        print(f"Web UI resources are current: {output}")
    return (embed, inputs, bundle, digest)


def verify_web_ui(root, embed, expected=None):
    """Reject stale resources; packaging must also match its invocation's prebuild proof."""
    state = root / ".pio/web-ui"
    _, inputs = input_fingerprints(root)
    bundle = frontend_digest(root / "interface/build")
    output, stamp_name, _ = deployment(root, embed)
    digest = output_digest(output)
    proof = (embed, inputs, bundle, digest)
    if (
        not bundle or not digest
        or read_stamp(state / "build.json") != [inputs, bundle]
        or read_stamp(state / stamp_name) != [[bundle, sha256(Path(__file__))], digest]
        or (expected is not None and proof != expected)
    ):
        raise RuntimeError(f"Web UI resources are missing, stale or damaged: {output}; rerun the build")


def verify_deployed_bundle(root, embed):
    """Compare the deployed JavaScript bytes with the same bundle used by browser tests."""
    verify_web_ui(root, embed)
    output, _, _ = deployment(root, embed)
    if embed:
        header = output.read_text(encoding="utf-8")
        match = re.search(
            rf"// {re.escape(BUNDLE)}\nconst uint8_t ESP_SVELTEKIT_DATA_\d+\[\] = \{{(.*?)\n\}};",
            header, re.DOTALL,
        )
        if not match:
            raise RuntimeError(f"Embedded bundle not found in {output}")
        compressed = bytes(int(byte, 16) for byte in re.findall(r"0x([0-9A-F]{2}),", match[1]))
    else:
        compressed = (output / (BUNDLE + ".gz")).read_bytes()
    if gzip.decompress(compressed) != (root / "interface/build" / BUNDLE).read_bytes():
        raise RuntimeError(f"Deployed JavaScript does not match the built bundle: {output}")
    print(f"Verified deployed JavaScript byte-for-byte: {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--littlefs", action="store_true", help="use data/www instead of WWWData.h")
    parser.add_argument("--check", action="store_true", help="verify current resources without rebuilding")
    options = parser.parse_args()
    project = Path(__file__).resolve().parents[1]
    if options.check:
        verify_deployed_bundle(project, not options.littlefs)
    else:
        prepare_web_ui(project, not options.littlefs)
