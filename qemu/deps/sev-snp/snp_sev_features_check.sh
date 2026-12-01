#!/usr/bin/env bash
#
# AMD SEV-SNP Secure TSC checks from inside the guest.
# Used by qemu/tests/snp_sev_features.py. Run as root.
#
# rdmsr (msr-tools) and gcc are prerequisites. The tp-qemu test installs
# them. This script does not. hwbp.c and freq.c must sit
# in the same directory as this script.
#
# An active feature is reported as PASS. A feature FAILs only when it was
# requested and is not active. Unrequested inactive features are reported.
#
#   DEBUG_SWAP=on        require DebugSwap active and a hardware breakpoint
#   SECURE_TSC=on        require SecureTSC and no TSC-unstable message in dmesg
#   TSC_FREQUENCY=<hz>   require effective and measured TSC freq ~= <hz>/1e6
#   TSC_TOL_MHZ=<n>      allowed MHz deviation for the dmesg frequency (default 3)
#   MEAS_TOL_MHZ=<n>     allowed MHz deviation for the timed measurement (default 5)
#   MEAS_SECS=<n>        measurement window in seconds, above 0 (default 5)
#
# Expected MHz may also be passed as $1. Set QUIET=1 to hide command echo.
#
# SEV_STATUS MSR 0xC0010131: bit 7 = DebugSwap, bit 11 = SecureTSC.
# GUEST_TSC_FREQ MSR 0xC0010134 bits[17:0] are the nominal MHz. The guest
# kernel's "Detected <X> MHz processor" line is the effective frequency and
# is what must match QEMU tsc-frequency.
#
# Errexit is off so every check is reported. Commands that must succeed
# are checked explicitly and exit 2 when the check cannot be evaluated.
set -uo pipefail

SEV_STATUS_MSR=0xC0010131       # MSR_AMD64_SEV / SEV_STATUS
GUEST_TSC_FREQ_MSR=0xC0010134   # MSR_AMD64_GUEST_TSC_FREQ (bits[17:0] = nominal MHz)
DEBUG_SWAP_BIT=7
SECURE_TSC_BIT=11
TSC_TOL_MHZ="${TSC_TOL_MHZ:-3}"
MEAS_TOL_MHZ="${MEAS_TOL_MHZ:-5}"
MEAS_SECS="${MEAS_SECS:-5}"
QUIET="${QUIET:-0}"
CS_DIR=/sys/devices/system/clocksource/clocksource0

require_uint() {
	local name=$1
	local value=$2
	if [[ -n "$value" && ! "$value" =~ ^[0-9]+$ ]]; then
		echo "Error: ${name} must be an unsigned integer, got '${value}'" >&2
		exit 2
	fi
}

require_uint TSC_FREQUENCY "${TSC_FREQUENCY:-}"
require_uint TSC_TOL_MHZ "$TSC_TOL_MHZ"
require_uint MEAS_TOL_MHZ "$MEAS_TOL_MHZ"
require_uint MEAS_SECS "$MEAS_SECS"
if (( 10#$MEAS_SECS == 0 )); then
	echo "Error: MEAS_SECS must be greater than 0" >&2
	exit 2
fi
require_uint "expected MHz" "${1:-}"

# Expected effective TSC MHz: positional arg wins, else derive from TSC_FREQUENCY.
EXP_MHZ="${1:-}"
if [[ -z "$EXP_MHZ" && -n "${TSC_FREQUENCY:-}" ]]; then
	EXP_MHZ=$(( TSC_FREQUENCY / 1000000 ))
fi

rc=0
pass(){ echo "PASS: $*"; }
fail(){ echo "FAIL: $*"; rc=1; }
info(){ echo "  $*"; }
echo_cmd(){ [[ "$QUIET" == "1" ]] || echo "  \$ $*"; }

# One SEV_STATUS read is decoded for every feature bit.
report_bit() {
	local name=$1 bit=$2 val=$3 want=$4
	if (( val )); then
		pass "${name} active (SEV_STATUS bit ${bit} = 1)"
	elif [[ "$want" == "on" ]]; then
		fail "${name} requested but NOT active (bit ${bit} = ${val})"
	else
		info "${name} inactive (bit ${bit} = ${val})"
	fi
}

# capture VAR CMD...: echo the command, run it (stderr hidden), store stdout in
# VAR, and print the raw output. Never aborts the script on non-zero exit.
capture(){
	local __var=$1; shift
	echo_cmd "$@"
	local __out
	__out=$("$@" 2>/dev/null) || true
	printf -v "$__var" '%s' "$__out"
	if [[ "$QUIET" != "1" ]]; then
		if [[ -n "$__out" ]]; then
			while IFS= read -r __l; do echo "    $__l"; done <<<"$__out"
		else
			echo "    <no output>"
		fi
	fi
}

if [[ $EUID -ne 0 ]]; then
	echo "Please run as root (needs /dev/cpu/*/msr and the clocksource)." >&2
	exit 2
fi

echo_cmd "modprobe msr"
modprobe msr 2>/dev/null || true

echo "=== SEV_STATUS (MSR ${SEV_STATUS_MSR}) ==="
capture raw rdmsr "${SEV_STATUS_MSR}"
if [[ -z "${raw:-}" ]]; then
	echo "Error: failed to read SEV_STATUS MSR ${SEV_STATUS_MSR}." >&2
	exit 2
fi
info "decoded raw = 0x${raw}"
sev=$(( 16#$raw ))

echo "=== Kernel-reported feature line ==="
echo_cmd "dmesg | grep -i Status:"
dmesg 2>/dev/null | grep -i 'Status:' || info "(no 'Status:' line; try: dmesg | grep -i sev)"

echo
echo "### debug-swap ###"
report_bit DebugSwap "$DEBUG_SWAP_BIT" $(( (sev >> DEBUG_SWAP_BIT) & 1 )) "${DEBUG_SWAP:-}"

echo
echo "### secure-tsc ###"
st=$(( (sev >> SECURE_TSC_BIT) & 1 ))
report_bit SecureTSC "$SECURE_TSC_BIT" "$st" "${SECURE_TSC:-}"
capture cs cat "${CS_DIR}/current_clocksource"
if [[ "$st" == "1" && "$cs" != "tsc" ]]; then
	info "note: Secure TSC is active but clocksource is '${cs}'. kvm-clock outranks tsc"
	info "      and is NOT protected; boot with 'no-kvmclock' (or 'clocksource=tsc')"
	info "      to make the guest actually use the secure TSC for timekeeping."
fi
echo_cmd "grep -w tsc_known_freq /proc/cpuinfo"
if grep -qw "tsc_known_freq" /proc/cpuinfo; then
	info "/proc/cpuinfo has tsc_known_freq (set by Secure TSC init)"
else
	info "/proc/cpuinfo does NOT have tsc_known_freq"
fi

echo
echo "### tsc-frequency ###"
if [[ "$st" == "1" ]]; then
	capture nominal rdmsr -d -f 17:0 "${GUEST_TSC_FREQ_MSR}"
	info "GUEST_TSC_FREQ MSR bits[17:0] = ${nominal:-?} MHz (nominal, pre-scale)"
	capture detline bash -c "dmesg | grep -oiE 'Detected [0-9]+\.[0-9]+ MHz processor' | head -1"
	det=$(grep -oE "[0-9]+\.[0-9]+" <<<"${detline:-}" | head -1)
	if [[ -n "$det" ]]; then
		det_round=$(printf "%.0f" "$det")
		info "effective TSC freq = ${det} MHz (~${det_round} MHz)"
	fi
	if [[ -n "$EXP_MHZ" ]]; then
		if [[ -n "${det:-}" ]]; then
			diff=$(( det_round > EXP_MHZ ? det_round - EXP_MHZ : EXP_MHZ - det_round ))
			if (( diff <= TSC_TOL_MHZ )); then
				pass "effective TSC freq ${det_round} MHz == ${EXP_MHZ} MHz (within ${TSC_TOL_MHZ} MHz)"
			else
				fail "effective TSC freq ${det_round} MHz != expected ${EXP_MHZ} MHz (diff ${diff})"
			fi
		else
			fail "could not read effective TSC freq from dmesg to compare against ${EXP_MHZ} MHz"
		fi
	elif [[ -n "${det:-}" ]]; then
		pass "effective TSC freq = ${det_round} MHz (no target given; set TSC_FREQUENCY to compare)"
	else
		info "(set TSC_FREQUENCY=<hz> or pass expected MHz as arg to auto-check)"
	fi
else
	info "secure-tsc not active; tsc-frequency only applies together with secure-tsc=on"
fi

SRC_DIR=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d) || {
	echo "Error: mktemp failed." >&2
	exit 2
}
trap 'rm -rf "$WORK"' EXIT

compile_one() {
	local name=$1
	local src="${SRC_DIR}/${name}.c"
	local bin="${WORK}/${name}"
	if [[ ! -f "$src" ]]; then
		echo "Error: missing ${src}" >&2
		return 1
	fi
	echo_cmd "gcc -O2 ${src} -o ${bin}"
	if ! gcc -O2 "$src" -o "$bin" 2>"${bin}.err"; then
		echo "compile ${src} failed" >&2
		cat "${bin}.err" >&2 || true
		return 1
	fi
}

need() {
	[[ -x "$1" ]] && return 0
	echo "Error: $2" >&2
	exit 2
}

nproc_n=$(nproc 2>/dev/null || echo 1)
compile_one hwbp
compile_one freq
[[ -n "${TSC_FREQUENCY:-}" ]] && need "$WORK/freq" "TSC frequency program did not compile."
[[ "${DEBUG_SWAP:-}" == "on" ]] && need "$WORK/hwbp" "debug-swap breakpoint program did not compile."

echo
echo "### debug-swap (hardware breakpoint) ###"
grep -qw debug_swap /proc/cpuinfo && info "/proc/cpuinfo advertises debug_swap"
if [[ -x "$WORK/hwbp" ]]; then
	echo_cmd "./hwbp   # perf HW write-breakpoint on a variable, then 1000 writes"
	fired=$("$WORK/hwbp" 2>/dev/null)
	hwbp_rc=$?
	info "hardware write-breakpoint fired ${fired:-?} times"
	if (( hwbp_rc == 0 )); then
		pass "debug-swap functional: HW breakpoint fired on every write (${fired})"
	elif [[ "${DEBUG_SWAP:-}" == "on" ]]; then
		fail "debug-swap requested but HW breakpoint did NOT fire on every write (fired=${fired:-?})"
	else
		info "HW breakpoint did not fire on every write (debug-swap likely off; not requested)"
	fi
else
	info "hwbp test unavailable (compile failed)"
fi

echo
echo "### secure-tsc (stable) ###"
want_stsc=0; [[ "${SECURE_TSC:-}" == "on" ]] && want_stsc=1

echo_cmd "dmesg | grep -Ei 'Marking TSC unstable|clocksource .*tsc.* unstable'"
unstable=$(dmesg 2>/dev/null | grep -Ei "Marking TSC unstable|clocksource .*tsc.* unstable" || true)
if [[ -n "$unstable" ]]; then
	while IFS= read -r line; do printf '    %s\n' "$line"; done <<<"$unstable"
	(( want_stsc )) && fail "TSC was marked unstable" || info "TSC was marked unstable"
else
	pass "TSC not marked unstable"
fi

cur=$(cat "$CS_DIR/current_clocksource" 2>/dev/null || true)
info "current_clocksource = ${cur:-?}"

echo
echo "### tsc-frequency (measured vs independent clock) ###"
avail=$(cat "$CS_DIR/available_clocksource" 2>/dev/null || true)
info "available_clocksource = ${avail:-?}"
switched=0; ref=""
if [[ "$cur" == "tsc" ]]; then
	for c in kvm-clock acpi_pm hpet; do
		[[ " $avail " == *" $c "* ]] && { ref="$c"; break; }
	done
	if [[ -n "$ref" ]]; then
		echo_cmd "echo $ref > $CS_DIR/current_clocksource   # temporary independent reference"
		echo "$ref" > "$CS_DIR/current_clocksource" 2>/dev/null && switched=1
	fi
fi
meas_cs=$(cat "$CS_DIR/current_clocksource" 2>/dev/null || true)

if [[ -x "$WORK/freq" ]]; then
	echo_cmd "./freq ${MEAS_SECS}   # RDTSC delta / elapsed(${meas_cs})"
	mhz=$("$WORK/freq" "$MEAS_SECS" 2>/dev/null || true)
	mhz_round=$(printf "%.0f" "${mhz:-0}")
	info "measured TSC = ${mhz:-?} MHz  (reference clock: ${meas_cs})"
	if [[ "$meas_cs" == "tsc" ]]; then
		info "warning: only TSC-based clock available -> measurement is self-referential"
		info "         (reflects kernel tsc_khz, not an independent real-time rate)"
	fi
	if [[ -n "$EXP_MHZ" ]]; then
		diff=$(( mhz_round > EXP_MHZ ? mhz_round - EXP_MHZ : EXP_MHZ - mhz_round ))
		if (( diff <= MEAS_TOL_MHZ )); then
			pass "measured TSC ${mhz_round} MHz == ${EXP_MHZ} MHz (within ${MEAS_TOL_MHZ} MHz)"
		else
			fail "measured TSC ${mhz_round} MHz != expected ${EXP_MHZ} MHz (diff ${diff})"
		fi
	else
		info "(set TSC_FREQUENCY=<hz> or pass expected MHz as arg to auto-check)"
	fi
fi

if (( switched )); then
	echo_cmd "echo $cur > $CS_DIR/current_clocksource   # restore"
	echo "$cur" > "$CS_DIR/current_clocksource" 2>/dev/null || true
fi

echo
[[ $rc -eq 0 ]] && echo "OVERALL: PASS" || echo "OVERALL: some checks FAILED"
exit $rc
