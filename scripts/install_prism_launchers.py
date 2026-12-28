"""Install the local VM launcher or upgrade Prism apps without moving Dock bookmarks."""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

APPS = {"terminal": "棱镜终端", "console": "棱镜控制台", "mac": "棱镜本机"}
REGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
            "LaunchServices.framework/Support/lsregister")


def bundle(base, mode):
    return base / ("Prism " + APPS[mode] + ".app")


def check_bundle(dst, mode):
    contents = dst / "Contents"
    for path in (dst, contents, contents / "Info.plist", contents / "MacOS", contents / "MacOS/Launcher"):
        if path.is_symlink():
            raise ValueError("应用路径包含符号链接，保留原应用")
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    if (info.get("CFBundleIdentifier") != "local.prism.launch." + mode
            or info.get("CFBundleExecutable") != "Launcher"):
        raise ValueError("应用标识不一致，保留原应用")


def local_app(base, candidate):
    contents = candidate / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    info = {
        "CFBundleIdentifier": "local.prism.launch.mac",
        "CFBundleName": candidate.stem, "CFBundleDisplayName": candidate.stem,
        "CFBundleShortVersionString": "1.0", "CFBundleVersion": "1",
        "CFBundleExecutable": "Launcher", "CFBundlePackageType": "APPL", "LSUIElement": True,
    }
    icon = bundle(base, "terminal") / "Contents/Resources/Prism.icns"
    if icon.is_file():
        (contents / "Resources").mkdir()
        shutil.copyfile(icon, contents / "Resources/Prism.icns")
        info["CFBundleIconFile"] = "Prism"
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))


def verify(app):
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", app], check=True)


def upgrade(project, base, modes):
    apps = []
    for mode in modes:
        dst = bundle(base, mode)
        existing = dst.exists() or dst.is_symlink()
        if existing or mode != "mac":
            check_bundle(dst, mode)
        apps.append((dst, existing))
    with tempfile.TemporaryDirectory(dir=base) as folder:
        stage = Path(folder)
        binary = stage / "Launcher"
        subprocess.run(["/usr/bin/swiftc", "-O", project / "scripts/PrismLauncher.swift",
                        "-o", binary], check=True)
        for dst, existing in apps:
            candidate = stage / dst.name
            if existing:
                shutil.copytree(dst, candidate, symlinks=True)
            else:
                local_app(base, candidate)
            shutil.copy2(binary, candidate / "Contents/MacOS/Launcher")
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", candidate], check=True)
            verify(candidate)

        private = project / ".runtime"
        private.mkdir(mode=0o700, exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="launchers-", dir=private))
        changed = []
        try:
            for dst, existing in apps:
                candidate = stage / dst.name
                if existing:
                    old = backup / (dst.stem + ".previous")
                    os.replace(dst / "Contents", old)
                    changed.append((dst, old))
                    os.replace(candidate / "Contents", dst / "Contents")
                else:
                    os.rename(candidate, dst)
                    changed.append((dst, None))
                verify(dst)
            for dst, _ in changed:
                subprocess.run([REGISTER, "-f", dst], check=True)
        except BaseException:
            for dst, old in reversed(changed):
                if old is None:
                    os.replace(dst, stage / dst.name)
                else:
                    if (dst / "Contents").exists():
                        os.replace(dst / "Contents", stage / dst.name / "Contents")
                    os.replace(old, dst / "Contents")
            raise


def install(local_only=False):
    base = Path.home() / "Applications"
    project = Path(__file__).resolve().parents[1]
    if project != (Path.home() / "Projects/fclaude").resolve():
        raise SystemExit("此启动器要求项目位于 ~/Projects/fclaude")
    base.mkdir(exist_ok=True)
    modes = ["mac"] if local_only else ["terminal", "console"]
    if not local_only and bundle(base, "mac").exists():
        modes.append("mac")
    upgrade(project, base, modes)
    print("已安装或更新 " + "、".join(APPS[m] for m in modes) + "，保留原 Dock 位置")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--local"]):
        raise SystemExit("usage: install_prism_launchers.py [--local]")
    try:
        install(local_only=bool(sys.argv[1:]))
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.CalledProcessError) as exc:
        sys.exit("启动器更新失败 · " + str(exc))
