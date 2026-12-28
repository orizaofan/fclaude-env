// Copyright 2026 fclaude contributors.
package version

import (
	"strings"
	"testing"
)

func TestSanitizeProcMounts(t *testing.T) {
	raw := strings.Join([]string{
		"none / overlay rw 0 0",
		"none /dev dev rw,nosuid,mode=0755 0 0",
		"none /sys sysfs ro,nosuid,noexec,dentry_cache_limit=1000 0 0",
		"none /proc proc rw,nosuid,noexec,dentry_cache_limit=1000 0 0",
		"none /etc/hosts 9p rw,trans=fd,rfdno=8,wfdno=8,directfs 0 0",
		"none /sys/fs/cgroup tmpfs ro,nosuid,noexec 0 0",
		"none /sys/fs/cgroup/cpu cgroup rw,cpu 0 0",
		"none /sys/fs/cgroup/job cgroup rw,job 0 0",
		"none /sys/fs/cgroup/pids cgroup rw,pids 0 0",
	}, "\n") + "\n"

	got := SanitizeProcMounts(raw)
	for _, forbidden := range []string{"overlay", "9p", "directfs", "trans=fd", "dentry_cache_limit", "/sys/fs/cgroup/job", "/sys/fs/cgroup/cpu"} {
		if strings.Contains(got, forbidden) {
			t.Errorf("SanitizeProcMounts leaked %q in:\n%s", forbidden, got)
		}
	}
	if !strings.Contains(got, "/dev/nvme0n1p2 / ext4 rw,relatime,errors=remount-ro 0 0") {
		t.Errorf("missing sanitized ext4 root in:\n%s", got)
	}
	if strings.Count(got, "cgroup2 /sys/fs/cgroup cgroup2 ") != 1 {
		t.Errorf("expected exactly 1 cgroup2 mount in:\n%s", got)
	}
}

func TestSanitizeProcMountInfo(t *testing.T) {
	raw := strings.Join([]string{
		"1 1 0:1 / / rw - overlay none rw",
		"2 1 0:2 / /proc rw,nosuid,noexec,dentry_cache_limit=1000 - proc none rw,dentry_cache_limit=1000",
		"3 1 0:3 / /etc/hosts rw - 9p none rw,trans=fd,directfs",
		"4 1 0:4 / /sys/fs/cgroup ro,nosuid,noexec - tmpfs none rw",
		"5 4 0:5 / /sys/fs/cgroup/job rw - cgroup none rw,job",
	}, "\n") + "\n"

	got := SanitizeProcMountInfo(raw)
	for _, forbidden := range []string{"overlay", "9p", "directfs", "dentry_cache_limit", "/sys/fs/cgroup/job"} {
		if strings.Contains(got, forbidden) {
			t.Errorf("SanitizeProcMountInfo leaked %q in:\n%s", forbidden, got)
		}
	}
	if !strings.Contains(got, " - ext4 /dev/nvme0n1p2 ") {
		t.Errorf("missing sanitized ext4 root in:\n%s", got)
	}
	if strings.Count(got, " - cgroup2 cgroup2 ") != 1 {
		t.Errorf("expected exactly 1 cgroup2 entry in:\n%s", got)
	}
}

func TestFormatStealthCPUInfo(t *testing.T) {
	orig := stealthCfg
	defer func() { stealthCfg = orig }()

	stealthCfg = StealthConfig{
		Enabled:      true,
		CPUModelName: "13th Gen Intel(R) Core(TM) i7-1365U",
		CPUVendorID:  "GenuineIntel",
		CPUMHz:       2600.0,
		CPUCacheSize: "12288 KB",
	}
	got := FormatStealthCPUInfo(2)
	if strings.Count(got, "processor\t:") != 2 {
		t.Fatalf("expected 2 processor entries, got:\n%s", got)
	}
	if !strings.Contains(got, "13th Gen Intel(R) Core(TM) i7-1365U") {
		t.Errorf("missing model name in:\n%s", got)
	}
	if strings.Contains(got, "hypervisor") {
		t.Errorf("hypervisor flag must not appear in stealth cpuinfo:\n%s", got)
	}
}

func TestEffectiveMemoryAndCPUs(t *testing.T) {
	orig := stealthCfg
	defer func() { stealthCfg = orig }()

	stealthCfg = StealthConfig{
		Enabled:       true,
		VirtualCPUs:   8,
		TotalMemoryMB: 16384,
	}
	if got := EffectiveCPUCores(2); got != 8 {
		t.Errorf("EffectiveCPUCores(2) = %d, want 8", got)
	}
	const giB = 1024 * 1024 * 1024
	tot, free := EffectiveMemoryBytes(1800*1024*1024, 512*1024*1024)
	if tot != 16*giB {
		t.Errorf("EffectiveMemoryBytes total = %d, want %d", tot, 16*giB)
	}
	if free != 16*giB-512*1024*1024 {
		t.Errorf("EffectiveMemoryBytes free = %d, want %d", free, 16*giB-512*1024*1024)
	}
}
