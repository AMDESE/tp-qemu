import os
import shlex

from avocado.utils import process
from virttest import data_dir, error_context, utils_misc, utils_package
from virttest.cpu import UnsupportedCPU, cpuid


@error_context.context_aware
def run(test, params, env):
    """
    Boot an SEV-SNP guest with Secure TSC and check it from inside the guest.

    1. Check that the host has SEV-SNP enabled.
    2. Check that CPUID 0x8000001F EAX bit 8 (Secure TSC) is set, and bit
       14 (debug-swap) too when debug_swap is on.
    3. Check that QEMU accepts secure-tsc, tsc-frequency and debug-swap.
    4. Boot the guest with those sev-snp-guest properties.
    5. Confirm the guest kernel reports SEV-SNP.
    6. Install rdmsr and gcc in the guest when either command is missing.
    7. Verify the Secure TSC status MSR and effective frequency, then
       exercise debug-swap with a hardware write breakpoint, and check
       the measured frequency.

    :param test: QEMU test object.
    :param params: Dictionary with the test parameters.
    :param env: Dictionary with test environment.
    """
    error_context.context("Check host SEV-SNP support", test.log.info)
    snp_module_path = params.get("snp_module_path", "")
    if not snp_module_path:
        test.cancel("Parameter snp_module_path is not set.")
    if not os.path.exists(snp_module_path):
        test.cancel(f"Host SEV-SNP support is missing: {snp_module_path}")
    with open(snp_module_path, encoding="utf-8") as snp_file:
        snp_status = snp_file.read().strip()
    if snp_status not in params.objects("module_status"):
        test.cancel(f"Host SEV-SNP is not enabled ({snp_module_path}={snp_status!r}).")

    error_context.context("Check host CPUID for Secure TSC", test.log.info)
    # CPUID 0x8000001F EAX bit 8 is Secure TSC. It has no /proc/cpuinfo flag.
    try:
        eax = cpuid(0x8000001F)[0]
    except UnsupportedCPU as details:
        test.error(f"Failed to read CPUID leaf 0x8000001F: {details}")
    if not eax & (1 << 8):
        test.cancel(
            "Host CPU does not support SEV-SNP Secure TSC "
            f"(CPUID 0x8000001F EAX=0x{eax:x}, bit 8 is clear)."
        )

    if params.get("debug_swap", "off") == "on":
        error_context.context("Check host CPUID for debug-swap", test.log.info)
        # CPUID 0x8000001F EAX bit 14 is debug-swap (/proc/cpuinfo: debug_swap).
        try:
            eax = cpuid(0x8000001F)[0]
        except UnsupportedCPU as details:
            test.error(f"Failed to read CPUID leaf 0x8000001F: {details}")
        if not eax & (1 << 14):
            test.cancel(
                "Host CPU does not support SEV-SNP debug-swap "
                f"(CPUID 0x8000001F EAX=0x{eax:x}, bit 14 is clear)."
            )

    error_context.context("Check QEMU Secure TSC support", test.log.info)
    # Development builds of QEMU 11.2 still report version 11.1.50, so
    # the property list is the gate instead of required_qemu.
    qemu_binary = utils_misc.get_qemu_binary(params)
    command = f"{qemu_binary} -object sev-snp-guest,help"
    result = process.run(
        command, timeout=30, ignore_status=True, shell=True, verbose=False
    )
    help_text = f"{result.stdout_text}{result.stderr_text}"
    missing = [
        prop
        for prop in ("secure-tsc", "tsc-frequency", "debug-swap")
        if prop not in help_text
    ]
    if missing:
        test.cancel(
            f"QEMU sev-snp-guest is missing {', '.join(missing)}. "
            f"Command: {command}\n{help_text.strip()}"
        )

    frequency = params.get_numeric("secure_tsc_frequency")
    if frequency <= 0:
        test.error("secure_tsc_frequency must be a positive frequency in Hz.")
    verify_tol = params.get_numeric("verify_tsc_tol_mhz")
    measure_tol = params.get_numeric("meas_tsc_tol_mhz")
    measure_secs = params.get_numeric("tsc_meas_secs")
    login_timeout = params.get_numeric("login_timeout", 240)
    cmd_timeout = params.get_numeric("guest_cmd_timeout", 900)
    guest_dir = params.get("guest_dir", "/var/tmp")
    snp_guest_check = params.get("snp_guest_check", "")
    script_name = params.get("guest_script", "")
    debug_swap = params.get("debug_swap", "off")
    prereq_cmds = params.objects("guest_prereq_cmds")
    required_pkgs = params.objects("required_pkgs")
    if not snp_guest_check:
        test.error("Parameter snp_guest_check is not set.")
    if not script_name:
        test.error("Parameter guest_script is not set.")
    if not prereq_cmds:
        test.error("Parameter guest_prereq_cmds is not set.")

    vm = None
    session = None
    try:
        error_context.context("Boot the SEV-SNP guest with Secure TSC", test.log.info)
        vm = env.get_vm(params["main_vm"])
        # Keep the QEMU property and the guest expectation on one value.
        vm.params["vm_secure_guest_object_options"] = (
            f"secure-tsc=on tsc-frequency={frequency} debug-swap={debug_swap}"
        )
        vm.create()
        vm.verify_alive()
        session = vm.wait_for_login(timeout=login_timeout)

        error_context.context("Confirm the guest is an SEV-SNP guest", test.log.info)
        status, output = session.cmd_status_output(snp_guest_check, timeout=240)
        if status != 0:
            test.error(f"Guest did not report SEV-SNP:\n{output}")

        error_context.context("Check guest prerequisites", test.log.info)
        prereq_check = " && ".join(
            f"command -v {shlex.quote(cmd)}" for cmd in prereq_cmds
        )
        status, output = session.cmd_status_output(prereq_check)
        if status != 0:
            if not required_pkgs:
                test.cancel(
                    "Guest prerequisites are missing and required_pkgs is not set.\n"
                    f"{output}"
                )
            if not utils_package.package_install(
                required_pkgs, session, timeout=cmd_timeout
            ):
                test.cancel("Cannot install guest packages: " + " ".join(required_pkgs))
            status, output = session.cmd_status_output(prereq_check)
            if status != 0:
                test.cancel(
                    f"Guest prerequisites are still missing after install:\n{output}"
                )

        error_context.context("Run Secure TSC guest checks", test.log.info)
        dep_dir = os.path.join(data_dir.get_deps_dir(), "sev-snp")
        session.cmd(f"mkdir -p {shlex.quote(guest_dir)}")
        for name in (script_name, "hwbp.c", "freq.c"):
            host_file = os.path.join(dep_dir, name)
            if not os.path.isfile(host_file):
                test.error(f"Guest dependency is missing: {host_file}")
            vm.copy_files_to(host_file, guest_dir)
        guest_script = os.path.join(guest_dir, script_name)
        session.cmd(f"chmod 755 {shlex.quote(guest_script)}")
        guest_cmd = (
            f"SECURE_TSC=on DEBUG_SWAP={debug_swap} TSC_FREQUENCY={frequency} "
            f"TSC_TOL_MHZ={verify_tol} MEAS_TOL_MHZ={measure_tol} "
            f"MEAS_SECS={measure_secs} {shlex.quote(guest_script)}"
        )
        status, output = session.cmd_status_output(guest_cmd, timeout=cmd_timeout)
        if status == 2:
            test.error(f"Guest check could not run ({guest_cmd}):\n{output}")
        if status != 0:
            test.fail(
                f"Guest check failed with status {status} ({guest_cmd}):\n{output}"
            )
        test.log.info("Guest check passed: %s\n%s", guest_cmd, output)
    finally:
        if session is not None:
            session.close()
        if vm is not None:
            vm.destroy()
