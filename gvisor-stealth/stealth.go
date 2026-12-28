// Copyright 2026 fclaude contributors.
//
// Runtime-configurable stealth profile loaded by gVisor Sentry on host startup
// (during package init(), BEFORE runsc boot enters chroot/seccomp).
// The container inside gVisor never sees the host config file or any env marker.

package version

import (
	"encoding/json"
	"fmt"
	"os"
	"strings"
)

const stealthConfigPath = "/etc/fclaude/stealth.json"

// StealthConfig holds optional workstation fingerprint overrides for Sentry.
type StealthConfig struct {
	Enabled         bool    `json:"enabled"`
	KernelRelease   string  `json:"kernel_release"`
	KernelVersion   string  `json:"kernel_version"`
	CPUModelName    string  `json:"cpu_model_name"`
	CPUVendorID     string  `json:"cpu_vendor_id"`
	CPUMHz          float64 `json:"cpu_mhz"`
	CPUCacheSize    string  `json:"cpu_cache_size"`
	VirtualCPUs     uint    `json:"virtual_cpus"`
	TotalMemoryMB   uint64  `json:"total_memory_mb"`
	DMIProductName  string  `json:"dmi_product_name"`
	DMISysVendor    string  `json:"dmi_sys_vendor"`
	DMIBoardVendor  string  `json:"dmi_board_vendor"`
	DMIBoardName    string  `json:"dmi_board_name"`
	DMIBiosVendor   string  `json:"dmi_bios_vendor"`
	UptimeOffsetSec float64 `json:"uptime_offset_sec"`
	CgroupPath      string  `json:"cgroup_path"`
	HideGVisorProc  bool    `json:"hide_gvisor_proc"`
	HideGVisorMount bool    `json:"hide_gvisor_mounts"`
}

var stealthCfg StealthConfig

func init() {
	path := os.Getenv("FCLAUDE_STEALTH_CONFIG")
	if path == "" {
		path = stealthConfigPath
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return
	}
	var cfg StealthConfig
	if err := json.Unmarshal(data, &cfg); err != nil || !cfg.Enabled {
		return
	}
	stealthCfg = cfg
	if cfg.KernelRelease != "" {
		release = cfg.KernelRelease
	}
	if cfg.KernelVersion != "" {
		LinuxVersion = cfg.KernelVersion
	}
}

// Stealth returns the active stealth configuration (zero-valued if disabled).
func Stealth() StealthConfig {
	return stealthCfg
}

// EffectiveCPUCores returns the virtualized logical core count for /proc/cpuinfo if configured.
func EffectiveCPUCores(actual uint) uint {
	if stealthCfg.Enabled && stealthCfg.VirtualCPUs > 0 {
		return stealthCfg.VirtualCPUs
	}
	return actual
}

// EffectiveMemoryBytes returns virtualized (totalBytes, freeBytes) for /proc/meminfo & sysinfo(2)
// while physical host Docker cgroup memory limits remain strictly enforced.
func EffectiveMemoryBytes(actualTotal, totalUsage uint64) (uint64, uint64) {
	total := actualTotal
	if stealthCfg.Enabled && stealthCfg.TotalMemoryMB > 0 {
		spoofed := stealthCfg.TotalMemoryMB * 1024 * 1024
		if spoofed > total {
			total = spoofed
		}
	}
	var free uint64
	if total > totalUsage {
		free = total - totalUsage
	}
	return total, free
}

// FormatStealthCPUInfo renders realistic Linux /proc/cpuinfo entries matching the profile.
func FormatStealthCPUInfo(cores uint) string {
	cfg := stealthCfg
	vendor := cfg.CPUVendorID
	if vendor == "" {
		if strings.Contains(strings.ToUpper(cfg.CPUModelName), "AMD") {
			vendor = "AuthenticAMD"
		} else {
			vendor = "GenuineIntel"
		}
	}
	mhz := cfg.CPUMHz
	if mhz <= 0 {
		mhz = 3400.000
	}
	cache := cfg.CPUCacheSize
	if cache == "" {
		cache = "24576 KB"
	}
	const stdFlags = "fpu vme de pse tsc msr pae mce cx8 apic sep mtrr pge mca cmov pat pse36 clflush mmx fxsr sse sse2 ss ht syscall nx pdpe1gb rdtscp lm constant_tsc art arch_perfmon rep_good nopl xtopology tsc_reliable nonstop_tsc cpuid pni pclmulqdq ssse3 fma cx16 pcid sse4_1 sse4_2 x2apic movbe popcnt aes xsave avx f16c rdrand lahf_lm abm 3dnowprefetch fsgsbase bmi1 avx2 smep bmi2 erms invpcid rdseed adx smap clflushopt sha_ni"

	var b strings.Builder
	for i := uint(0); i < cores; i++ {
		fmt.Fprintf(&b,
			"processor\t: %d\n"+
				"vendor_id\t: %s\n"+
				"cpu family\t: 6\n"+
				"model\t\t: 183\n"+
				"model name\t: %s\n"+
				"stepping\t: 1\n"+
				"microcode\t: 0x11d\n"+
				"cpu MHz\t\t: %.3f\n"+
				"cache size\t: %s\n"+
				"physical id\t: 0\n"+
				"siblings\t: %d\n"+
				"core id\t\t: %d\n"+
				"cpu cores\t: %d\n"+
				"apicid\t\t: %d\n"+
				"initial apicid\t: %d\n"+
				"fpu\t\t: yes\n"+
				"fpu_exception\t: yes\n"+
				"cpuid level\t: 32\n"+
				"wp\t\t: yes\n"+
				"flags\t\t: %s\n"+
				"bugs\t\t: spectre_v1 spectre_v2 spec_store_bypass\n"+
				"bogomips\t: %.2f\n"+
				"clflush size\t: 64\n"+
				"cache_alignment\t: 64\n"+
				"address sizes\t: 46 bits physical, 48 bits virtual\n"+
				"power management:\n\n",
			i, vendor, cfg.CPUModelName, mhz, cache, cores, i, cores, i, i, stdFlags, mhz*2.0,
		)
	}
	return b.String()
}

func stripGVisorMountOpts(opts string) string {
	parts := strings.Split(opts, ",")
	kept := make([]string, 0, len(parts))
	for _, p := range parts {
		if strings.HasPrefix(p, "dentry_cache_limit=") || strings.HasPrefix(p, "trans=") || p == "directfs" {
			continue
		}
		if p != "" {
			kept = append(kept, p)
		}
	}
	if len(kept) == 0 {
		return "rw"
	}
	return strings.Join(kept, ",")
}

// SanitizeProcMounts rewrites gVisor/overlay/9p/cgroup-v1-job lines in /proc/[pid]/mounts.
func SanitizeProcMounts(raw string) string {
	var out strings.Builder
	emittedCgroup2 := false
	for _, line := range strings.Split(raw, "\n") {
		if line == "" {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) < 4 {
			continue
		}
		mntPoint, fsType := fields[1], fields[2]
		if mntPoint == "/" && (fsType == "overlay" || fsType == "9p") {
			out.WriteString("/dev/nvme0n1p2 / ext4 rw,relatime,errors=remount-ro 0 0\n")
			continue
		}
		if fsType == "9p" || strings.Contains(line, "directfs") || strings.Contains(line, "trans=fd") || strings.Contains(line, "gofer") {
			continue
		}
		// Collapse gVisor cgroup v1 mounts (including Borg/gVisor `job` controller) into modern cgroup2.
		if mntPoint == "/sys/fs/cgroup" || strings.HasPrefix(mntPoint, "/sys/fs/cgroup/") {
			if !emittedCgroup2 {
				out.WriteString("cgroup2 /sys/fs/cgroup cgroup2 rw,nosuid,nodev,noexec,relatime,nsdelegate,memory_recursiveprot 0 0\n")
				emittedCgroup2 = true
			}
			continue
		}
		fields[3] = stripGVisorMountOpts(fields[3])
		out.WriteString(strings.Join(fields, " "))
		out.WriteByte('\n')
	}
	return out.String()
}

// SanitizeProcMountInfo rewrites gVisor/overlay/9p/cgroup-v1-job lines in /proc/[pid]/mountinfo.
func SanitizeProcMountInfo(raw string) string {
	var out strings.Builder
	emittedCgroup2 := false
	for _, line := range strings.Split(raw, "\n") {
		if line == "" {
			continue
		}
		parts := strings.SplitN(line, " - ", 2)
		if len(parts) != 2 {
			continue
		}
		leftFields := strings.Fields(parts[0])
		rightFields := strings.Fields(parts[1])
		if len(leftFields) < 6 || len(rightFields) < 3 {
			continue
		}
		mntPoint := leftFields[4]
		fsType := rightFields[0]

		if mntPoint == "/" && (fsType == "overlay" || fsType == "9p") {
			out.WriteString(parts[0])
			out.WriteString(" - ext4 /dev/nvme0n1p2 rw,errors=remount-ro\n")
			continue
		}
		if fsType == "9p" || strings.Contains(line, "directfs") || strings.Contains(line, "trans=fd") || strings.Contains(line, "gofer") {
			continue
		}
		if mntPoint == "/sys/fs/cgroup" || strings.HasPrefix(mntPoint, "/sys/fs/cgroup/") {
			if !emittedCgroup2 && mntPoint == "/sys/fs/cgroup" {
				leftFields[5] = "rw,nosuid,nodev,noexec,relatime"
				out.WriteString(strings.Join(leftFields, " "))
				out.WriteString(" - cgroup2 cgroup2 rw,nsdelegate,memory_recursiveprot\n")
				emittedCgroup2 = true
			}
			continue
		}
		leftFields[5] = stripGVisorMountOpts(leftFields[5])
		rightFields[2] = stripGVisorMountOpts(rightFields[2])
		out.WriteString(strings.Join(leftFields, " "))
		out.WriteString(" - ")
		out.WriteString(strings.Join(rightFields, " "))
		out.WriteByte('\n')
	}
	return out.String()
}
