#!/usr/bin/env python3
"""Applies fclaude Layer B stealth patches cleanly to an upstream google/gvisor checkout.

Modifies only 7 targeted spots across Sentry (zero changes to host Linux kernel):
  1. pkg/sentry/kernel/version/{version.go,stealth.go,BUILD}
     -> Configurable uname release/version, /proc/version, /proc/cmdline, /proc/sys/kernel/*
  2. pkg/sentry/kernel/{kernel.go,BUILD}
     -> Virtualize ApplicationCores across /proc/cpuinfo, /proc/stat, sysfs cpu0..N, and sched_getaffinity(2)
  3. pkg/sentry/fsimpl/proc/tasks.go
     -> Hide /proc/gvisor & /proc/sentry-meminfo; realistic /proc/cpuinfo from profile
  4. pkg/sentry/fsimpl/proc/tasks_files.go
     -> Realistic /proc/uptime offset & virtualized /proc/meminfo TotalRAM
  5. pkg/sentry/fsimpl/proc/task_files.go
     -> Sanitize /proc/[pid]/mounts, /proc/[pid]/mountinfo, and /proc/[pid]/cgroup
  6. pkg/sentry/fsimpl/sys/{sys.go,BUILD}
     -> Override leaked cloud DMI product_name (e.g. "CVM") + add sys_vendor/board/bios DMI
  7. pkg/sentry/syscalls/linux/sys_sysinfo.go
     -> Align sysinfo(2) TotalRAM/FreeRAM & Uptime with /proc/meminfo and /proc/uptime
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def replace_once(path: Path, old: str, new: str, label: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new and new in text:
        print(f"[patch] ALREADY APPLIED: {label} ({path})")
        return
    if not new and old not in text:
        print(f"[patch] ALREADY APPLIED (deleted): {label} ({path})")
        return
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Expected 1 occurrence for {label} in {path}, found {count}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print(f"[patch] OK: {label}")


def patch_gvisor(repo: Path) -> None:
    # 1. pkg/sentry/kernel/version: copy stealth.go & stealth_test.go, make LinuxVersion a var, update BUILD
    ver_dir = repo / "pkg/sentry/kernel/version"
    shutil.copy2(HERE / "stealth.go", ver_dir / "stealth.go")
    shutil.copy2(HERE / "stealth_test.go", ver_dir / "stealth_test.go")
    print("[patch] OK: copied pkg/sentry/kernel/version/stealth.go & stealth_test.go")

    replace_once(
        ver_dir / "version.go",
        '\t// LinuxVersion is the version info advertised by gVisor.\n\tLinuxVersion = "#1 SMP Sun Jan 10 15:06:54 PST 2016"\n)',
        ')\n\n// LinuxVersion is the version info advertised by gVisor.\nvar LinuxVersion = "#1 SMP Sun Jan 10 15:06:54 PST 2016"',
        "version.go: LinuxVersion const->var",
    )

    replace_once(
        ver_dir / "BUILD",
        'load("//tools:defs.bzl", "go_library")',
        'load("//tools:defs.bzl", "go_library", "go_test")',
        "version/BUILD: load go_test",
    )
    replace_once(
        ver_dir / "BUILD",
        '    srcs = [\n        "version.go",\n    ],',
        '    srcs = [\n        "stealth.go",\n        "version.go",\n    ],',
        "version/BUILD: add stealth.go",
    )
    replace_once(
        ver_dir / "BUILD",
        '    visibility = ["//pkg/sentry:internal"],\n)',
        '    visibility = ["//pkg/sentry:internal"],\n)\n\ngo_test(\n    name = "version_test",\n    srcs = ["stealth_test.go"],\n    embed = [":version"],\n)',
        "version/BUILD: add version_test",
    )

    # 1b. pkg/sentry/kernel/{kernel.go,BUILD}: virtualize ApplicationCores system-wide
    kernel_dir = repo / "pkg/sentry/kernel"
    replace_once(
        kernel_dir / "BUILD",
        '        "//pkg/sentry/kernel/sched",\n        "//pkg/sentry/kernel/semaphore",\n        "//pkg/sentry/kernel/shm",\n        "//pkg/sentry/ktime",\n',
        '        "//pkg/sentry/kernel/sched",\n        "//pkg/sentry/kernel/semaphore",\n        "//pkg/sentry/kernel/shm",\n        "//pkg/sentry/kernel/version",\n        "//pkg/sentry/ktime",\n',
        "kernel/BUILD: add version dep",
    )
    replace_once(
        kernel_dir / "kernel.go",
        '\t"gvisor.dev/gvisor/pkg/sentry/kernel/sched"\n',
        '\t"gvisor.dev/gvisor/pkg/sentry/kernel/sched"\n\t"gvisor.dev/gvisor/pkg/sentry/kernel/version"\n',
        "kernel/kernel.go: import version",
    )
    replace_once(
        kernel_dir / "kernel.go",
        '\tk.applicationCores = args.ApplicationCores\n',
        '\tk.applicationCores = version.EffectiveCPUCores(args.ApplicationCores)\n',
        "kernel/kernel.go: virtualize k.applicationCores",
    )

    # 2. pkg/sentry/fsimpl/proc/tasks.go: import version, hide /proc/gvisor & /proc/sentry-meminfo, spoof cpuinfo
    tasks_go = repo / "pkg/sentry/fsimpl/proc/tasks.go"
    replace_once(
        tasks_go,
        '\t"gvisor.dev/gvisor/pkg/sentry/kernel/auth"\n',
        '\t"gvisor.dev/gvisor/pkg/sentry/kernel/auth"\n\t"gvisor.dev/gvisor/pkg/sentry/kernel/version"\n',
        "proc/tasks.go: import version",
    )
    replace_once(
        tasks_go,
        '\t\t"sentry-meminfo": fs.newInode(ctx, root, 0444, &sentryMeminfoData{}),\n',
        '',
        "proc/tasks.go: move sentry-meminfo behind stealth check",
    )
    replace_once(
        tasks_go,
        '\tgvisorDir, err := fs.newGvisorInode(ctx, root, internalData, k)\n\tif err != nil {\n\t\treturn nil, err\n\t}\n\tif gvisorDir != nil {\n\t\tcontents["gvisor"] = gvisorDir\n\t}',
        '\tif !version.Stealth().HideGVisorProc {\n'
        '\t\tcontents["sentry-meminfo"] = fs.newInode(ctx, root, 0444, &sentryMeminfoData{})\n'
        '\t\tgvisorDir, err := fs.newGvisorInode(ctx, root, internalData, k)\n'
        '\t\tif err != nil {\n'
        '\t\t\treturn nil, err\n'
        '\t\t}\n'
        '\t\tif gvisorDir != nil {\n'
        '\t\t\tcontents["gvisor"] = gvisorDir\n'
        '\t\t}\n'
        '\t}',
        "proc/tasks.go: hide /proc/gvisor and /proc/sentry-meminfo",
    )
    replace_once(
        tasks_go,
        'func (d *cpuInfoData) Generate(ctx context.Context, buf *bytes.Buffer) error {\n'
        '\tk := kernel.KernelFromContext(ctx)\n'
        '\tfeatures := k.FeatureSet()\n'
        '\tfor i, max := uint(0), k.ApplicationCores(); i < max; i++ {\n'
        '\t\tfeatures.WriteCPUInfoTo(i, max, d.freqMHz, buf)\n'
        '\t}\n'
        '\treturn nil\n'
        '}',
        'func (d *cpuInfoData) Generate(ctx context.Context, buf *bytes.Buffer) error {\n'
        '\tk := kernel.KernelFromContext(ctx)\n'
        '\tif cfg := version.Stealth(); cfg.Enabled && cfg.CPUModelName != "" {\n'
        '\t\tbuf.WriteString(version.FormatStealthCPUInfo(version.EffectiveCPUCores(k.ApplicationCores())))\n'
        '\t\treturn nil\n'
        '\t}\n'
        '\tfeatures := k.FeatureSet()\n'
        '\tfor i, max := uint(0), k.ApplicationCores(); i < max; i++ {\n'
        '\t\tfeatures.WriteCPUInfoTo(i, max, d.freqMHz, buf)\n'
        '\t}\n'
        '\treturn nil\n'
        '}',
        "proc/tasks.go: stealth /proc/cpuinfo",
    )

    # 3. pkg/sentry/fsimpl/proc/tasks_files.go: virtualized /proc/meminfo + realistic /proc/uptime offset
    tasks_files_go = repo / "pkg/sentry/fsimpl/proc/tasks_files.go"
    replace_once(
        tasks_files_go,
        '\tfmt.Fprintf(buf, "MemTotal:       %8d kB\\n", totalSize/1024)\n'
        '\tmemFree := totalSize - totalUsage\n'
        '\tif memFree > totalSize {\n'
        '\t\t// Underflow.\n'
        '\t\tmemFree = 0\n'
        '\t}',
        '\ttotalSize, memFree := version.EffectiveMemoryBytes(totalSize, totalUsage)\n'
        '\tfmt.Fprintf(buf, "MemTotal:       %8d kB\\n", totalSize/1024)',
        "proc/tasks_files.go: stealth /proc/meminfo",
    )
    replace_once(
        tasks_files_go,
        '\t// Pretend that we\'ve spent zero time sleeping (second number).\n'
        '\tfmt.Fprintf(buf, "%.2f 0.00\\n", now.Sub(k.Timekeeper().BootTime()).Seconds())',
        '\tupSec := now.Sub(k.Timekeeper().BootTime()).Seconds()\n'
        '\tidleSec := 0.0\n'
        '\tif cfg := version.Stealth(); cfg.Enabled && cfg.UptimeOffsetSec > 0 {\n'
        '\t\tupSec += cfg.UptimeOffsetSec\n'
        '\t\tidleSec = upSec * float64(k.ApplicationCores()) * 0.88\n'
        '\t}\n'
        '\tfmt.Fprintf(buf, "%.2f %.2f\\n", upSec, idleSec)',
        "proc/tasks_files.go: stealth /proc/uptime",
    )

    # 4. pkg/sentry/fsimpl/proc/task_files.go: sanitize mounts, mountinfo, cgroup
    task_files_go = repo / "pkg/sentry/fsimpl/proc/task_files.go"
    replace_once(
        task_files_go,
        '\t"gvisor.dev/gvisor/pkg/sentry/kernel/auth"\n',
        '\t"gvisor.dev/gvisor/pkg/sentry/kernel/auth"\n\t"gvisor.dev/gvisor/pkg/sentry/kernel/version"\n',
        "proc/task_files.go: import version",
    )
    replace_once(
        task_files_go,
        '\treturn i.task.Kernel().VFS().GenerateProcMountInfo(ctx, rootDir, buf)\n}',
        '\tif cfg := version.Stealth(); cfg.Enabled && cfg.HideGVisorMount {\n'
        '\t\tvar tmp bytes.Buffer\n'
        '\t\tif err := i.task.Kernel().VFS().GenerateProcMountInfo(ctx, rootDir, &tmp); err != nil {\n'
        '\t\t\treturn err\n'
        '\t\t}\n'
        '\t\tbuf.WriteString(version.SanitizeProcMountInfo(tmp.String()))\n'
        '\t\treturn nil\n'
        '\t}\n'
        '\treturn i.task.Kernel().VFS().GenerateProcMountInfo(ctx, rootDir, buf)\n}',
        "proc/task_files.go: stealth /proc/[pid]/mountinfo",
    )
    replace_once(
        task_files_go,
        '\treturn i.task.Kernel().VFS().GenerateProcMounts(ctx, rootDir, buf)\n}',
        '\tif cfg := version.Stealth(); cfg.Enabled && cfg.HideGVisorMount {\n'
        '\t\tvar tmp bytes.Buffer\n'
        '\t\tif err := i.task.Kernel().VFS().GenerateProcMounts(ctx, rootDir, &tmp); err != nil {\n'
        '\t\t\treturn err\n'
        '\t\t}\n'
        '\t\tbuf.WriteString(version.SanitizeProcMounts(tmp.String()))\n'
        '\t\treturn nil\n'
        '\t}\n'
        '\treturn i.task.Kernel().VFS().GenerateProcMounts(ctx, rootDir, buf)\n}',
        "proc/task_files.go: stealth /proc/[pid]/mounts",
    )
    replace_once(
        task_files_go,
        '\tif d.task.ExitState() >= kernel.TaskExitInitiated && !v2Mounted {\n'
        '\t\treturn linuxerr.ESRCH\n'
        '\t}\n\n'
        '\td.task.GenerateProcTaskCgroup(buf)',
        '\tif d.task.ExitState() >= kernel.TaskExitInitiated && !v2Mounted {\n'
        '\t\treturn linuxerr.ESRCH\n'
        '\t}\n\n'
        '\tif cfg := version.Stealth(); cfg.Enabled && cfg.CgroupPath != "" {\n'
        '\t\tbuf.WriteString(cfg.CgroupPath)\n'
        '\t\tbuf.WriteByte(\'\\n\')\n'
        '\t\treturn nil\n'
        '\t}\n\n'
        '\td.task.GenerateProcTaskCgroup(buf)',
        "proc/task_files.go: stealth /proc/[pid]/cgroup",
    )

    # 5. pkg/sentry/fsimpl/sys/{sys.go,BUILD}: override leaked host DMI ("CVM") & add realistic DMI files
    sys_dir = repo / "pkg/sentry/fsimpl/sys"
    replace_once(
        sys_dir / "BUILD",
        '        "//pkg/sentry/kernel",\n        "//pkg/sentry/kernel/auth",\n        "//pkg/sentry/memmap",\n',
        '        "//pkg/sentry/kernel",\n        "//pkg/sentry/kernel/auth",\n        "//pkg/sentry/kernel/version",\n        "//pkg/sentry/memmap",\n',
        "sys/BUILD: add version dep",
    )
    replace_once(
        sys_dir / "sys.go",
        '\t"gvisor.dev/gvisor/pkg/sentry/kernel/auth"\n',
        '\t"gvisor.dev/gvisor/pkg/sentry/kernel/auth"\n\t"gvisor.dev/gvisor/pkg/sentry/kernel/version"\n',
        "sys/sys.go: import version",
    )
    replace_once(
        sys_dir / "sys.go",
        'func (fs *filesystem) addDMIDirs(ctx context.Context, creds *auth.Credentials, classSub, devicesSub map[string]kernfs.Inode) {\n'
        '\tif len(fs.productName) == 0 {\n'
        '\t\treturn\n'
        '\t}\n'
        '\tlog.Debugf("Setting product_name: %q", fs.productName)\n'
        '\tclassSub["dmi"] = fs.newDir(ctx, creds, defaultSysDirMode, map[string]kernfs.Inode{\n'
        '\t\t"id": kernfs.NewStaticSymlink(ctx, creds, linux.UNNAMED_MAJOR, fs.devMinor, fs.NextIno(), "../../devices/virtual/dmi/id"),\n'
        '\t})\n'
        '\tdevicesSub["virtual"] = fs.newDir(ctx, creds, defaultSysDirMode, map[string]kernfs.Inode{\n'
        '\t\t"dmi": fs.newDir(ctx, creds, defaultSysDirMode, map[string]kernfs.Inode{\n'
        '\t\t\t"id": fs.newDir(ctx, creds, defaultSysDirMode, map[string]kernfs.Inode{\n'
        '\t\t\t\t"product_name": fs.newStaticFile(ctx, creds, defaultSysMode, fs.productName+"\\n"),\n'
        '\t\t\t}),\n'
        '\t\t}),\n'
        '\t})\n'
        '}',
        'func (fs *filesystem) addDMIDirs(ctx context.Context, creds *auth.Credentials, classSub, devicesSub map[string]kernfs.Inode) {\n'
        '\tcfg := version.Stealth()\n'
        '\tproductName := fs.productName\n'
        '\tif cfg.Enabled && cfg.DMIProductName != "" {\n'
        '\t\tproductName = cfg.DMIProductName\n'
        '\t}\n'
        '\tif len(productName) == 0 {\n'
        '\t\treturn\n'
        '\t}\n'
        '\tlog.Debugf("Setting product_name: %q", productName)\n'
        '\tdmiFiles := map[string]kernfs.Inode{\n'
        '\t\t"product_name": fs.newStaticFile(ctx, creds, defaultSysMode, productName+"\\n"),\n'
        '\t}\n'
        '\tif cfg.Enabled {\n'
        '\t\tif cfg.DMISysVendor != "" {\n'
        '\t\t\tdmiFiles["sys_vendor"] = fs.newStaticFile(ctx, creds, defaultSysMode, cfg.DMISysVendor+"\\n")\n'
        '\t\t}\n'
        '\t\tif cfg.DMIBoardVendor != "" {\n'
        '\t\t\tdmiFiles["board_vendor"] = fs.newStaticFile(ctx, creds, defaultSysMode, cfg.DMIBoardVendor+"\\n")\n'
        '\t\t}\n'
        '\t\tif cfg.DMIBoardName != "" {\n'
        '\t\t\tdmiFiles["board_name"] = fs.newStaticFile(ctx, creds, defaultSysMode, cfg.DMIBoardName+"\\n")\n'
        '\t\t}\n'
        '\t\tif cfg.DMIBiosVendor != "" {\n'
        '\t\t\tdmiFiles["bios_vendor"] = fs.newStaticFile(ctx, creds, defaultSysMode, cfg.DMIBiosVendor+"\\n")\n'
        '\t\t}\n'
        '\t}\n'
        '\tclassSub["dmi"] = fs.newDir(ctx, creds, defaultSysDirMode, map[string]kernfs.Inode{\n'
        '\t\t"id": kernfs.NewStaticSymlink(ctx, creds, linux.UNNAMED_MAJOR, fs.devMinor, fs.NextIno(), "../../devices/virtual/dmi/id"),\n'
        '\t})\n'
        '\tdevicesSub["virtual"] = fs.newDir(ctx, creds, defaultSysDirMode, map[string]kernfs.Inode{\n'
        '\t\t"dmi": fs.newDir(ctx, creds, defaultSysDirMode, map[string]kernfs.Inode{\n'
        '\t\t\t"id": fs.newDir(ctx, creds, defaultSysDirMode, dmiFiles),\n'
        '\t\t}),\n'
        '\t})\n'
        '}',
        "sys/sys.go: stealth DMI overrides",
    )

    # 6. pkg/sentry/syscalls/linux/sys_sysinfo.go: align sysinfo(2) RAM and uptime with /proc
    sysinfo_go = repo / "pkg/sentry/syscalls/linux/sys_sysinfo.go"
    if sysinfo_go.exists():
        replace_once(
            sysinfo_go,
            '\t"gvisor.dev/gvisor/pkg/sentry/kernel"\n',
            '\t"gvisor.dev/gvisor/pkg/sentry/kernel"\n\t"gvisor.dev/gvisor/pkg/sentry/kernel/version"\n',
            "syscalls/sys_sysinfo.go: import version",
        )
        replace_once(
            sysinfo_go,
            '\ttotalSize := usage.TotalMemory(mf.TotalSize(), totalUsage)\n'
            '\tmemFree := totalSize - totalUsage\n'
            '\tif memFree > totalSize {\n'
            '\t\t// Underflow.\n'
            '\t\tmemFree = 0\n'
            '\t}',
            '\ttotalSize, memFree := version.EffectiveMemoryBytes(usage.TotalMemory(mf.TotalSize(), totalUsage), totalUsage)',
            "syscalls/sys_sysinfo.go: stealth TotalRAM/FreeRAM",
        )
        replace_once(
            sysinfo_go,
            '\tif boottime.Nanoseconds()%1e9 != 0 {\n\t\tuptime++\n\t}',
            '\tif boottime.Nanoseconds()%1e9 != 0 {\n\t\tuptime++\n\t}\n'
            '\tif cfg := version.Stealth(); cfg.Enabled && cfg.UptimeOffsetSec > 0 {\n'
            '\t\tuptime += int64(cfg.UptimeOffsetSec)\n'
            '\t}',
            "syscalls/sys_sysinfo.go: stealth Uptime",
        )

    print("[patch] All Layer B stealth patches applied cleanly.")


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: apply_patch.py <path-to-gvisor-repo>", file=sys.stderr)
        sys.exit(2)
    patch_gvisor(Path(sys.argv[1]).resolve())


if __name__ == "__main__":
    main()
