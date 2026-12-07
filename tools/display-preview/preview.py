#!/usr/bin/env python3
"""Render a departure board's screen on the PC with the firmware's own drawing code.

    tools/display-preview/preview.py [device|payload.json] [-o out.png] [--at EPOCH] [--clock]

device defaults to departure-board-001; its payload is fetched live from the board
server (what the board would get if it synced now): $BUSBOARD_SERVER, or the host and
port in the firmware's credentials.h. Output defaults to build/board.png here. Rebuilds the host binary
whenever display-driver.cpp/.h changes, so edit the firmware and re-run.
"""
import argparse, json, os, re, subprocess, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
FW = REPO / "src/departure-board"
GFX = Path.home() / "Arduino/libraries/Adafruit_GFX_Library"
BUILD = HERE / "build"


def server_url() -> str:
    """The board server the firmware talks to: $BUSBOARD_SERVER, else credentials.h's host and port."""
    if os.environ.get("BUSBOARD_SERVER"):
        return os.environ["BUSBOARD_SERVER"].rstrip("/")
    creds = (FW / "credentials.h").read_text()
    host = re.search(r'#define\s+BOARD_SERVER_HOST\s+"([^"]+)"', creds)
    port = re.search(r'#define\s+BOARD_SERVER_PORT\s+\(?(\d+)', creds)
    if not host:
        raise SystemExit("no BOARD_SERVER_HOST in credentials.h; set BUSBOARD_SERVER=http://host:port")
    return f"http://{host.group(1)}:{port.group(1) if port else 80}"


def build() -> Path:
    exe = BUILD / "preview"
    sources = [HERE / "main.cpp", FW / "display-driver.cpp", GFX / "Adafruit_GFX.cpp",
               FW / "src/third-party/QRCode/src/rm_qrcode.c"]
    deps = sources + [FW / "display-driver.h", FW / "board-config.h", *HERE.glob("stubs/*.h")]
    if exe.exists() and exe.stat().st_mtime > max(p.stat().st_mtime for p in deps):
        return exe
    BUILD.mkdir(exist_ok=True)
    objs = []
    for src in sources:
        obj = BUILD / (src.stem + ".o")
        cc = ["gcc", "-std=c11"] if src.suffix == ".c" else ["g++", "-std=c++17"]
        # board-config.h needs a board; the pins don't matter for drawing
        subprocess.run([*cc, "-O1", "-w", "-DARDUINO=100", "-DARDUINO_ADAFRUIT_FEATHER_ESP32S3_NOPSRAM",
                        "-I", str(HERE / "stubs"), "-I", str(FW), "-I", str(GFX),
                        "-c", str(src), "-o", str(obj)], check=True)
        objs.append(str(obj))
    subprocess.run(["g++", *objs, "-o", str(exe)], check=True)
    return exe


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source", nargs="?", default="departure-board-001")
    ap.add_argument("-o", "--out", default=str(BUILD / "board.png"))
    ap.add_argument("--at", type=int, help="draw as of this epoch (default: the payload's now)")
    ap.add_argument("--clock", action="store_true", help="clock times only (overnight mode)")
    ap.add_argument("--scale", type=int, default=1)
    a = ap.parse_args()

    if a.source.endswith(".json"):
        payload = json.loads(Path(a.source).read_text())
    else:
        with urllib.request.urlopen(f"{server_url()}/v1/boards/{a.source}/payload", timeout=20) as r:
            payload = json.load(r)
        BUILD.mkdir(exist_ok=True)
        (BUILD / "payload.json").write_text(json.dumps(payload, indent=1))

    now = a.at or payload["now"]
    lines = [f"{now} {int(payload.get('live', True))} {int(a.clock)} {payload['stop']}"]
    for d in payload["deps"]:
        lines.append("\t".join(str(x) for x in (d["r"], d["h"], d["t"])))

    exe = build()
    pbm = BUILD / "board.pbm"
    subprocess.run([str(exe), str(pbm)], input="\n".join(lines) + "\n", text=True, check=True)

    from PIL import Image
    img = Image.open(pbm).convert("L")
    if a.scale > 1:
        img = img.resize((img.width * a.scale, img.height * a.scale), Image.NEAREST)
    img.save(a.out)
    print(a.out)


if __name__ == "__main__":
    main()
